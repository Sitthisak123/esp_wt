import time
import struct
import math
from PyQt5.QtWidgets import QWidget, QHBoxLayout, QPushButton, QLabel, QMessageBox
from tools.offset_repair.core.base_module import BaseStepModule
from tools.offset_repair.core.snapshot_db import is_unit_matched
from tools.offset_repair.ui.camera_overlay import CameraOverlayHUD
import src.utils.mul as mul


class StepViewModule(BaseStepModule):
    def __init__(self):
        super().__init__(
            step_id="get_view",
            step_index=3,
            step_title="3. getView (สแกน Camera & View Matrix พร้อม Overlay ไกด์หมุนกล้อง)",
            step_desc="สแกนหา OFF_CAMERA_PTR และ OFF_VIEW_MATRIX โดยใช้ Transparent Overlay จับเวลาหมุนกล้อง 6 วินาทีเพื่อตรวจสอบ Orthogonality และ Dynamic Matrix Changes"
        )
        self.preflight_instructions = (
            "📌 ข้อกำหนดก่อนเริ่มสแกน:\n"
            "1. อยู่ในแมพ Test Drive ในมุมมองบุคคลที่สาม (3rd Person View) หรือ Commander View\n"
            "2. กดปุ่ม [🎥 เริ่มหมุนกล้องด้วย Overlay (6s)] และปฏิบัติตามคำแนะนำบนหน้าจอเกม (หันซ้าย-ขวา 6s, ก้ม-เงย 6s, อยู่นิ่งๆ 6s)"
        )
        self.overlay_hud = None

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
        return True, "พร้อมสแกน View Matrix (CGame พร้อมใช้งาน)"

    def scan(self, game_ctx, snapshot_db, shared_state) -> list[dict]:
        scanner = game_ctx.scanner
        cgame = game_ctx.cgame_ptr or shared_state.get("cgame_ptr", 0)

        cam_p_std = 0
        if scanner and cgame:
            raw_c = scanner.read_mem(cgame + mul.OFF_CAMERA_PTR, 8)
            if raw_c and len(raw_c) == 8:
                cam_p_std = struct.unpack("<Q", raw_c)[0]

        candidates = []
        # Candidate 1: ค่ามาตรฐานจาก mul.py (Camera 0x660, Matrix 0x1D8)
        candidates.append({
            "offset": (mul.OFF_CAMERA_PTR, mul.OFF_VIEW_MATRIX),
            "label": f"Primary Matrix (Camera {hex(mul.OFF_CAMERA_PTR)}, Matrix {hex(mul.OFF_VIEW_MATRIX)})",
            "score": 98.0,
            "is_default": True,
            "cam_off": mul.OFF_CAMERA_PTR,
            "matrix_off": mul.OFF_VIEW_MATRIX,
            "value": cam_p_std,
        })

        # ค้นหา alternative camera ptrs และ matrix offsets ที่เป็นไปได้
        if scanner and cgame:
            cam_offsets = [0x660, 0x670, 0x668, 0x6f8, 0x708, 0x640, 0x650, 0x658]
            mat_offsets = [0x1D8, 0x1C0, 0x1A0, 0x120, 0x198, 0x118, 0x1B8, 0x1C8, 0x1D0, 0x1E0]

            for c_off in cam_offsets:
                raw_c = scanner.read_mem(cgame + c_off, 8)
                if raw_c and len(raw_c) == 8:
                    cam_p = struct.unpack("<Q", raw_c)[0]
                    if mul.is_valid_ptr(cam_p):
                        for m_off in mat_offsets:
                            if (c_off, m_off) == (mul.OFF_CAMERA_PTR, mul.OFF_VIEW_MATRIX):
                                continue
                            raw_mat = scanner.read_mem(cam_p + m_off, 64)
                            if raw_mat and len(raw_mat) == 64:
                                vals = struct.unpack("<16f", raw_mat)
                                if all(math.isfinite(v) for v in vals):
                                    dir_sq = vals[3]**2 + vals[7]**2 + vals[11]**2
                                    if 0.5 < dir_sq < 2.0:
                                        score = 90.0 if 0.85 <= math.sqrt(dir_sq) <= 1.15 else 80.0
                                        candidates.append({
                                            "offset": (c_off, m_off),
                                            "label": f"Alternative (Camera {hex(c_off)}, Matrix {hex(m_off)})",
                                            "score": score,
                                            "is_default": False,
                                            "cam_off": c_off,
                                            "matrix_off": m_off,
                                            "value": cam_p,
                                        })

        self.candidates = candidates
        return candidates

    def compare(self, game_ctx, snapshot_db, selected_candidate, shared_state) -> list[dict]:
        diffs = []
        scanner = game_ctx.scanner
        cgame = game_ctx.cgame_ptr or shared_state.get("cgame_ptr", 0)

        cam_off = selected_candidate.get("cam_off", mul.OFF_CAMERA_PTR) if selected_candidate else mul.OFF_CAMERA_PTR
        mat_off = selected_candidate.get("matrix_off", mul.OFF_VIEW_MATRIX) if selected_candidate else mul.OFF_VIEW_MATRIX

        cam_ptr = 0
        if scanner and cgame:
            raw_c = scanner.read_mem(cgame + cam_off, 8)
            if raw_c and len(raw_c) == 8:
                cam_ptr = struct.unpack("<Q", raw_c)[0]

        # Unit Binding Check
        binded_unit = snapshot_db.get_binded_unit()
        is_bound_ok, bound_name, bound_msg = self.check_unit_binding(game_ctx, snapshot_db)
        diffs.append({
            "field": "🔗 Unit Binding Check",
            "live_val": f"{game_ctx.current_unit_name}",
            "snap_val": f"{binded_unit or 'ยังไม่ได้ผูก'}",
            "status": "match" if is_bound_ok else "warn",
            "notes": "มุมมองกล้อง & FOV มีความเฉพาะเจาะจงตามยูนิต"
        })

        # 1. Camera Pointer Offset
        diffs.append({
            "field": "Camera Pointer Offset",
            "live_val": f"{hex(cam_off)} (Pointer: {hex(cam_ptr)})",
            "snap_val": hex(mul.OFF_CAMERA_PTR),
            "status": "match" if mul.is_valid_ptr(cam_ptr) else "warn",
            "notes": "ชี้ไปยังโครงสร้างกล้องมุมมอง (Camera Struct)"
        })

        # 2. View Matrix Offset
        diffs.append({
            "field": "View Matrix Offset",
            "live_val": hex(mat_off),
            "snap_val": hex(mul.OFF_VIEW_MATRIX),
            "status": "match" if mat_off == mul.OFF_VIEW_MATRIX else "warn",
            "notes": "ตำแหน่ง 4x4 View-Projection Matrix ภายใน Camera Struct"
        })

        # 3. View-Projection Matrix Validation
        if scanner and mul.is_valid_ptr(cam_ptr):
            raw_m = scanner.read_mem(cam_ptr + mat_off, 64)
            if raw_m and len(raw_m) == 64:
                m = struct.unpack("<16f", raw_m)
                
                # Direction Vector Norm (W-Axis of Dagor View Matrix)
                dir_len = math.sqrt(m[3]**2 + m[7]**2 + m[11]**2)
                is_dir_valid = (0.85 <= dir_len <= 1.15)
                diffs.append({
                    "field": "Camera Direction Vector Norm (W-Axis)",
                    "live_val": f"{dir_len:.3f}",
                    "snap_val": "1.000",
                    "status": "match" if is_dir_valid else "mismatch",
                    "notes": "เวกเตอร์ทิศทางกล้องของ Dagor Engine ต้องมีความยาว 1.0 เสมอ"
                })

                # Aspect Ratio & Perspective Scaling
                r0_len = math.sqrt(m[0]**2 + m[1]**2 + m[2]**2)
                r1_len = math.sqrt(m[4]**2 + m[5]**2 + m[6]**2)
                is_scaling_valid = (0.5 <= r0_len <= 3.0 and 0.5 <= r1_len <= 3.5)
                diffs.append({
                    "field": "Projection Scaling (Aspect & FOV)",
                    "live_val": f"Scale_X={r0_len:.2f}, Scale_Y={r1_len:.2f}",
                    "snap_val": "Perspective Valid (0.5 - 3.0)",
                    "status": "match" if is_scaling_valid else "warn",
                    "notes": "อัตราส่วนสเกล Aspect Ratio และ Perspective FOV"
                })

                # World-To-Screen Projection Verification with Live Player Unit
                my_u = game_ctx.my_unit_ptr or shared_state.get("my_unit_ptr", 0)
                if my_u:
                    pos = mul.get_unit_pos(scanner, my_u)
                    if pos:
                        w2s = mul.world_to_screen(m, pos[0], pos[1], pos[2], 1920, 1080)
                        if w2s and math.isfinite(w2s[0]) and math.isfinite(w2s[1]):
                            dist = w2s[2]
                            diffs.append({
                                "field": "Live W2S Player Projection (3D->2D)",
                                "live_val": f"X={w2s[0]:.0f}px, Y={w2s[1]:.0f}px, Dist={dist:.1f}m",
                                "snap_val": "Center Screen (960, 540-900)",
                                "status": "match" if (400 <= w2s[0] <= 1520 and 300 <= w2s[1] <= 1050) else "warn",
                                "notes": "ทดสอบฉายภาพ 3D พิกัดรถผู้เล่นลงบนจอ 1920x1080 กลางจอ"
                            })

                # 4. Detailed 4x4 Matrix Sub-table (Collapsible)
                diffs.append({
                    "field": "📐 4x4 View-Projection Matrix Detail",
                    "live_val": f"W-Norm={dir_len:.3f}, Scaling=({r0_len:.2f}, {r1_len:.2f})",
                    "snap_val": "W-Norm=1.000 (Valid Dagor Matrix)",
                    "status": "match" if is_dir_valid and is_scaling_valid else "warn",
                    "notes": "คลิกเพื่อกางดูค่าองค์ประกอบทั้ง 4 แถวของ Matrix",
                    "children": [
                        {
                            "field": "Vehicle Model / Camera Right & Aspect",
                            "live_val": f"[{m[0]:.4f}, {m[1]:.4f}, {m[2]:.4f}, {m[3]:.4f}]",
                            "snap_val": f"Len={r0_len:.2f} (Aspect Scale)",
                            "status": "match",
                            "notes": "เวกเตอร์แกน X ของมุมมองกล้อง (Row 0)",
                            "is_high_priority": True,
                        },
                        {
                            "field": "Row 1 (Camera Up & FOV)",
                            "live_val": f"[{m[4]:.4f}, {m[5]:.4f}, {m[6]:.4f}, {m[7]:.4f}]",
                            "snap_val": f"Len={r1_len:.2f} (FOV Scale)",
                            "status": "match",
                            "notes": "เวกเตอร์แกน Y ของมุมมองกล้อง",
                        },
                        {
                            "field": "Row 2 (Camera Forward / Depth)",
                            "live_val": f"[{m[8]:.4f}, {m[9]:.4f}, {m[10]:.4f}, {m[11]:.4f}]",
                            "snap_val": "Z-Axis Direction & Depth Clip",
                            "status": "match",
                            "notes": "เวกเตอร์แกน Z (ทิศทางพุ่งไปข้างหน้า)",
                        },
                        {
                            "field": "Row 3 (Camera Position / W-Clip)",
                            "live_val": f"[{m[12]:.2f}, {m[13]:.2f}, {m[14]:.2f}, {m[15]:.2f}]",
                            "snap_val": "Translation Offset",
                            "status": "match",
                            "notes": "ตำแหน่งและ Translation component ของกล้อง",
                        },
                    ]
                })

        shared_state["cam_ptr"] = cam_ptr
        shared_state["view_matrix_off"] = mat_off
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
            return False, f"⛔ ไม่อนุญาตให้ Verify: {bind_msg} (มุมมอง FOV และ Camera แตกต่างตามยูนิต ต้องใช้ '{binded_unit}' เท่านั้น)"

        cam_off = selected_candidate.get("cam_off", mul.OFF_CAMERA_PTR)
        mat_off = selected_candidate.get("matrix_off", mul.OFF_VIEW_MATRIX)
        cgame = game_ctx.cgame_ptr or shared_state.get("cgame_ptr", 0)
        scanner = game_ctx.scanner

        cam_ptr = shared_state.get("cam_ptr", 0) or selected_candidate.get("value", 0)
        if (not mul.is_valid_ptr(cam_ptr)) and scanner and cgame:
            raw_c = scanner.read_mem(cgame + cam_off, 8)
            if raw_c and len(raw_c) == 8:
                cam_ptr = struct.unpack("<Q", raw_c)[0]
                shared_state["cam_ptr"] = cam_ptr

        if not mul.is_valid_ptr(cam_ptr):
            return False, "Camera Pointer ไม่ถูกต้อง (Null หรือ Invalid Pointer)"

        # ตรวจสอบความถูกต้องของ Matrix 16 floats
        if scanner and cam_ptr:
            raw_m = scanner.read_mem(cam_ptr + mat_off, 64)
            if raw_m and len(raw_m) == 64:
                m = struct.unpack("<16f", raw_m)
                dir_len = math.sqrt(m[3]**2 + m[7]**2 + m[11]**2)
                if not (0.80 <= dir_len <= 1.20):
                    return False, f"Direction Vector ของ Matrix ไม่ถูกต้อง (Length: {dir_len:.2f})"

        self.is_verified = True
        return True, "ยืนยัน Camera Pointer และ View Matrix สำเร็จ!"

    def export_offsets(self, selected_candidate, shared_state) -> dict[str, int]:
        cam_off = selected_candidate.get("cam_off", mul.OFF_CAMERA_PTR) if selected_candidate else mul.OFF_CAMERA_PTR
        mat_off = selected_candidate.get("matrix_off", mul.OFF_VIEW_MATRIX) if selected_candidate else mul.OFF_VIEW_MATRIX
        return {
            "OFF_CAMERA_PTR": cam_off,
            "OFF_VIEW_MATRIX": mat_off,
        }

    def build_custom_widget(self, parent_widget, controller=None):
        widget = QWidget(parent_widget)
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(0, 5, 0, 5)

        btn_overlay = QPushButton("🎥 เปิด Overlay ไกด์หมุนกล้อง 6 วินาที (Start Camera Guide Overlay)", widget)
        btn_overlay.setStyleSheet("background-color: #0288D1; color: white; font-weight: bold; padding: 8px 16px; border-radius: 4px;")

        def _on_click():
            if self.overlay_hud is None:
                self.overlay_hud = CameraOverlayHUD()

            # เชื่อมต่อ Live Memory Context เพื่อให้ Overlay แสดง Telemetry และวัดการหมุนกล้องจริง
            selected = self.selected_candidate or (self.candidates[0] if self.candidates else None)
            cam_off = selected.get("cam_off", mul.OFF_CAMERA_PTR) if selected else mul.OFF_CAMERA_PTR
            mat_off = selected.get("matrix_off", mul.OFF_VIEW_MATRIX) if selected else mul.OFF_VIEW_MATRIX
            scanner = controller.game_ctx.scanner if controller else None
            cgame = controller.game_ctx.cgame_ptr if controller else 0
            cam_p = controller.shared_state.get("cam_ptr", 0) if controller else 0

            self.overlay_hud.setup_live_context(
                scanner=scanner,
                cgame_ptr=cgame,
                cam_off=cam_off,
                mat_off=mat_off,
                cam_ptr=cam_p
            )

            def _on_guide_completed():
                self.is_verified = True
                self.verified_message = "✅ หมุนกล้องและตรวจสอบ View Matrix สมบูรณ์แล้ว"
                if controller:
                    controller._run_scan_for_current_step()

            try:
                self.overlay_hud.allPhasesCompleted.disconnect()
            except Exception:
                pass
            self.overlay_hud.allPhasesCompleted.connect(_on_guide_completed)
            self.overlay_hud.start_guide()

        btn_overlay.clicked.connect(_on_click)
        layout.addWidget(btn_overlay)
        layout.addStretch()
        return widget

    def capture_snapshot_from_step(self, controller, parent_widget=None):
        """บันทึก View Matrix ลง Snapshot โดยทำ Smart Merge กับ Snapshot เดิม ไม่ลบ all_units ของสเต็ปก่อนหน้า"""
        if not controller or not controller.game_ctx:
            return
        game_ctx = controller.game_ctx
        game_ctx.refresh(force=True)
        scanner = game_ctx.scanner
        cgame = game_ctx.cgame_ptr
        vname = game_ctx.current_unit_name or "Unknown"
        vtype = game_ctx.current_unit_type or "ground"

        if not scanner or not cgame:
            QMessageBox.warning(parent_widget or controller, "ข้อผิดพลาด", "ไม่สามารถเชื่อมต่อ Game Memory Scanner หรือไม่พบ CGame Pointer")
            return

        selected = self.selected_candidate or (self.candidates[0] if self.candidates else None)
        cam_off = selected.get("cam_off", mul.OFF_CAMERA_PTR) if selected else mul.OFF_CAMERA_PTR
        mat_off = selected.get("matrix_off", mul.OFF_VIEW_MATRIX) if selected else mul.OFF_VIEW_MATRIX

        cam_ptr = 0
        raw_c = scanner.read_mem(cgame + cam_off, 8)
        if raw_c and len(raw_c) == 8:
            cam_ptr = struct.unpack("<Q", raw_c)[0]

        if not mul.is_valid_ptr(cam_ptr):
            QMessageBox.warning(parent_widget or controller, "ข้อผิดพลาด", f"Camera Pointer ไม่ถูกต้อง (Null หรือ Invalid Pointer @ cgame+{hex(cam_off)})")
            return

        raw_m = scanner.read_mem(cam_ptr + mat_off, 64)
        if not raw_m or len(raw_m) != 64:
            QMessageBox.warning(parent_widget or controller, "ข้อผิดพลาด", "ไม่สามารถอ่าน View Matrix (64 bytes) จาก Camera Struct ได้")
            return

        m = struct.unpack("<16f", raw_m)
        dir_len = math.sqrt(m[3]**2 + m[7]**2 + m[11]**2)
        r0_len = math.sqrt(m[0]**2 + m[1]**2 + m[2]**2)
        r1_len = math.sqrt(m[4]**2 + m[5]**2 + m[6]**2)

        view_dict = {
            "cam_off": cam_off,
            "matrix_off": mat_off,
            "cam_ptr": cam_ptr,
            "matrix": [round(float(v), 5) for v in m],
            "dir_norm": round(float(dir_len), 4),
            "aspect_scale": round(float(r0_len), 4),
            "fov_scale": round(float(r1_len), 4),
            "captured_at": time.time(),
        }

        # ดึง Snapshot ที่มีอยู่แล้วเพื่อทำ Smart Merge โดยไม่ลบ/ทำลาย all_units หรือ ballistics ของเดิม
        all_snaps = controller.snapshot_db.get_all_snapshots()
        matching_snaps = [s for s in all_snaps if is_unit_matched(s.get("vehicle_name", ""), vname)]

        if matching_snaps:
            for s in matching_snaps:
                data_dict = s.get("data", {})
                data_dict["view"] = view_dict
                controller.snapshot_db.save_snapshot(
                    name=s["name"],
                    vehicle_name=s["vehicle_name"],
                    vehicle_type=s["vehicle_type"],
                    data_dict=data_dict
                )
            saved_name = matching_snaps[-1]["name"]
        else:
            saved_name = f"snapshot_{vname}_{len(all_snaps) + 1}"
            data_dict = {
                "my_unit": {"short_name": vname, "unit_id": 1, "state": 0, "team": 1},
                "all_units": [],
                "bbox": {"units": [{"short_name": vname, "dim": [3.0, 2.5, 6.0]}]},
                "ballistics": {"speed": 795.0, "mass": 9.2, "caliber": 0.085, "cx": 0.32},
                "view": view_dict,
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
        controller._load_step(2)

        QMessageBox.information(
            parent_widget or controller,
            "สำเร็จ",
            f"บันทึก View Matrix Snapshot ลงใน '{saved_name}' สำหรับยูนิต '{vname}' เรียบร้อยแล้ว!\n\n"
            f"• W-Norm: {dir_len:.3f}\n"
            f"• Scaling: X={r0_len:.2f}, Y={r1_len:.2f}\n"
            f"• ข้อมูล All Units จากสเต็ปก่อนหน้าถูกเก็บรักษาไว้อย่างสมบูรณ์"
        )


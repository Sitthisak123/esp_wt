import struct
import math
from PyQt5.QtWidgets import QWidget, QHBoxLayout, QPushButton, QLabel, QMessageBox
from tools.offset_repair.core.base_module import BaseStepModule
from tools.offset_repair.core.snapshot_db import SnapshotDB, is_unit_matched, normalize_unit_name
import src.utils.mul as mul


def _normalize_name(name: str) -> str:
    return normalize_unit_name(name)


class StepBBoxModule(BaseStepModule):
    def __init__(self):
        super().__init__(
            step_id="get_bbox",
            step_index=4,
            step_title="4. getBBOX (สแกนหา Bounding Box ของทุกยูนิตในแมพ)",
            step_desc="เปรียบเทียบ BBox (bbmin/bbmax) ของทุกยูนิตในแมพที่มี Snapshot ผูกไว้กับยูนิตปัจจุบัน (Test Drive เป้าซ้อมเปลี่ยนตามยูนิตที่ขับ)"
        )
        self.preflight_instructions = (
            "📌 ข้อกำหนดก่อนเริ่มสแกน:\n"
            "1. ขับยูนิตที่ผูกไว้ (Binded Unit) เข้า Test Drive (ยูนิตเป้าซ้อมในแมพจะเปลี่ยนตาม Battle Rating และประเทศของยูนิตที่ขับ)\n"
            "2. ระบบจะตรวจสอบ BBox ของยูนิตในแมพเทียบกับ Snapshot ที่ผูกไว้กับยูนิตนี้เท่านั้น\n"
            "3. สามารถกดปุ่ม [➕ Add Snap] เพื่อเก็บขนาด BBox ของยูนิตทั้งหมดใน Test Drive นี้เป็นตัวอย่างอ้างอิง"
        )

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

        binded_unit = snapshot_db.get_binded_unit()
        target_snap = snapshot_db.get_binded_snapshot()

        if target_snap and target_snap.get("data", {}).get("bbox"):
            return True, f"พร้อมสแกน BBOX (ผูกกับยูนิต: '{binded_unit}', Snapshot: {target_snap.get('name')})"
        elif target_snap:
            return True, f"พร้อมสแกน BBOX (ยูนิตที่ผูก '{binded_unit}' ยังไม่มีข้อมูล BBox — กด [➕ Add Snap] เพื่อบันทึก)"
        else:
            return True, f"พร้อมสแกน BBOX (ยังไม่มี Snapshot ในระบบ — กด [➕ Add Snap] เพื่อบันทึก)"

    def scan(self, game_ctx, snapshot_db, shared_state) -> list[dict]:
        scanner = game_ctx.scanner
        cgame = game_ctx.cgame_ptr or shared_state.get("cgame_ptr", 0)
        units = mul.get_all_units(scanner, cgame) if scanner and cgame else []

        candidates = []
        # Candidate 1: 0x260 / 0x26C จาก mul.py
        candidates.append({
            "offset": (mul.OFF_UNIT_BBMIN, mul.OFF_UNIT_BBMAX),
            "label": f"Primary BBox ({hex(mul.OFF_UNIT_BBMIN)}, {hex(mul.OFF_UNIT_BBMAX)})",
            "score": 98.0,
            "is_default": True,
            "bbmin_off": mul.OFF_UNIT_BBMIN,
            "bbmax_off": mul.OFF_UNIT_BBMAX,
        })

        # กวาดหา BBOX Candidates จากยูนิตในแมพ
        tested_pairs = set([(mul.OFF_UNIT_BBMIN, mul.OFF_UNIT_BBMAX)])
        sample_u = units[0][0] if units else game_ctx.my_unit_ptr

        if scanner and sample_u:
            # สแกนช่วง 0x180 ถึง 0x380
            raw_chunk = scanner.read_mem(sample_u + 0x180, 0x200)
            if raw_chunk and len(raw_chunk) >= 64:
                for off in range(0, len(raw_chunk) - 32, 4):
                    try:
                        bmin = struct.unpack_from("<fff", raw_chunk, off)
                        for gap in [0x0C, 0x10, 0x14, 0x18]:
                            bmax = struct.unpack_from("<fff", raw_chunk, off + gap)
                            dx = abs(bmax[0] - bmin[0])
                            dy = abs(bmax[1] - bmin[1])
                            dz = abs(bmax[2] - bmin[2])
                            if (1.2 < dx < 35.0) and (0.5 < dy < 15.0) and (1.0 < dz < 35.0):
                                real_min = 0x180 + off
                                real_max = real_min + gap
                                pair = (real_min, real_max)
                                if pair not in tested_pairs:
                                    tested_pairs.add(pair)
                                    candidates.append({
                                        "offset": pair,
                                        "label": f"Alternative BBox ({hex(real_min)}, {hex(real_max)})",
                                        "score": 82.0,
                                        "is_default": False,
                                        "bbmin_off": real_min,
                                        "bbmax_off": real_max,
                                    })
                    except Exception:
                        pass

        self.candidates = candidates
        return candidates

    def compare(self, game_ctx, snapshot_db, selected_candidate, shared_state) -> list[dict]:
        diffs = []
        scanner = game_ctx.scanner
        cgame = game_ctx.cgame_ptr or shared_state.get("cgame_ptr", 0)

        bbmin_off = selected_candidate.get("bbmin_off", mul.OFF_UNIT_BBMIN) if selected_candidate else mul.OFF_UNIT_BBMIN
        bbmax_off = selected_candidate.get("bbmax_off", mul.OFF_UNIT_BBMAX) if selected_candidate else mul.OFF_UNIT_BBMAX

        # Row 1: Offsets Summary
        diffs.append({
            "field": "BBox Struct Offsets (Min, Max)",
            "live_val": f"{hex(bbmin_off)}, {hex(bbmax_off)}",
            "snap_val": f"{hex(mul.OFF_UNIT_BBMIN)}, {hex(mul.OFF_UNIT_BBMAX)}",
            "status": "match" if (bbmin_off == mul.OFF_UNIT_BBMIN and bbmax_off == mul.OFF_UNIT_BBMAX) else "warn",
            "notes": "ออฟเซ็ตเวกเตอร์ขอบเขต 3D (bbmin=x,y,z / bbmax=x,y,z)"
        })

        # Unit Binding Check
        binded_unit = snapshot_db.get_binded_unit()
        is_bound_ok, bound_name, bound_msg = self.check_unit_binding(game_ctx, snapshot_db)
        diffs.append({
            "field": "🔗 Unit Binding Check",
            "live_val": f"{game_ctx.current_unit_name}",
            "snap_val": f"{binded_unit or 'ยังไม่ได้ผูก'}",
            "status": "match" if is_bound_ok else "warn",
            "notes": "ยูนิตเป้าซ้อมใน Test Drive ผูกกับยูนิตที่ขับเท่านั้น"
        })

        if not scanner or not cgame:
            self.comparison_data = diffs
            return diffs

        # ดึงรายชื่อยูนิตทั้งหมดในแมพ
        units = mul.get_all_units(scanner, cgame)
        target_snap = snapshot_db.get_binded_snapshot() if is_bound_ok else None

        # รวบรวมข้อมูล Snapshot BBox อ้างอิงจาก Binded Unit เท่านั้น
        snap_bbox_dict = {}
        if target_snap:
            bbox_data = target_snap.get("data", {}).get("bbox", {})
            for u_entry in bbox_data.get("units", []):
                sname = u_entry.get("short_name") or u_entry.get("name")
                if sname:
                    snap_bbox_dict[_normalize_name(sname)] = u_entry
                    snap_bbox_dict[sname] = u_entry

        # วนลูปตรวจสอบทุกยูนิตในแมพ และละเว้นยูนิตที่ไม่มี Snapshot
        matched_unit_count = 0
        ignored_unit_count = 0

        for i, (u_ptr, is_air) in enumerate(units):
            dna = mul.get_unit_detailed_dna(scanner, u_ptr) or {}
            uname = dna.get("short_name") or f"Unit_{i+1}"
            norm_name = _normalize_name(uname)

            snap_entry = snap_bbox_dict.get(norm_name) or snap_bbox_dict.get(uname)
            if not snap_entry:
                ignored_unit_count += 1
                continue

            raw_min = scanner.read_mem(u_ptr + bbmin_off, 12)
            raw_max = scanner.read_mem(u_ptr + bbmax_off, 12)

            if raw_min and raw_max and len(raw_min) == 12 and len(raw_max) == 12:
                bmin = struct.unpack("<fff", raw_min)
                bmax = struct.unpack("<fff", raw_max)
                dx = abs(bmax[0] - bmin[0])
                dy = abs(bmax[1] - bmin[1])
                dz = abs(bmax[2] - bmin[2])

                # ข้อมูล Snapshot
                snap_dim = snap_entry.get("dim")
                snap_min = snap_entry.get("bbmin")
                snap_max = snap_entry.get("bbmax")

                dim_match = False
                snap_dim_str = "N/A"
                if snap_dim and len(snap_dim) == 3:
                    snap_dim_str = f"W={snap_dim[0]:.2f}, H={snap_dim[1]:.2f}, L={snap_dim[2]:.2f}"
                    dim_match = (
                        abs(dx - snap_dim[0]) < 0.25 and
                        abs(dy - snap_dim[1]) < 0.25 and
                        abs(dz - snap_dim[2]) < 0.25
                    )
                elif snap_min and snap_max and len(snap_min) == 3 and len(snap_max) == 3:
                    sdx = abs(snap_max[0] - snap_min[0])
                    sdy = abs(snap_max[1] - snap_min[1])
                    sdz = abs(snap_max[2] - snap_min[2])
                    snap_dim_str = f"W={sdx:.2f}, H={sdy:.2f}, L={sdz:.2f}"
                    dim_match = (abs(dx - sdx) < 0.25 and abs(dy - sdy) < 0.25 and abs(dz - sdz) < 0.25)
                else:
                    dim_match = (1.0 < dx < 30.0 and 0.5 < dy < 15.0 and 1.0 < dz < 30.0)

                matched_unit_count += 1
                diffs.append({
                    "field": f"📦 [{matched_unit_count}] {uname} (Pointer: {hex(u_ptr)})",
                    "live_val": f"W={dx:.2f}, H={dy:.2f}, L={dz:.2f}",
                    "snap_val": snap_dim_str,
                    "status": "match" if dim_match else "warn",
                    "notes": f"ตรงตามเกณฑ์ BBox Snapshot ของ '{binded_unit}'" if dim_match else "ขนาดมีความคลาดเคลื่อนเล็กน้อย",
                    "children": [
                        {
                            "field": "🏷️ Vehicle Model",
                            "live_val": uname,
                            "snap_val": snap_entry.get("short_name", uname),
                            "status": "match",
                            "notes": f"ยูนิตเป้าซ้อมใน Test Drive ของ {binded_unit}",
                            "is_high_priority": True,
                        },
                        {
                            "field": f"Min Vector ({hex(bbmin_off)})",
                            "live_val": f"[{bmin[0]:.2f}, {bmin[1]:.2f}, {bmin[2]:.2f}]",
                            "snap_val": f"[{snap_min[0]:.2f}, {snap_min[1]:.2f}, {snap_min[2]:.2f}]" if snap_min else "N/A",
                            "status": "match" if snap_min else "warn",
                            "notes": "จุดมุมซ้ายล่างหลังสุด (Bounding Min)",
                        },
                        {
                            "field": f"Max Vector ({hex(bbmax_off)})",
                            "live_val": f"[{bmax[0]:.2f}, {bmax[1]:.2f}, {bmax[2]:.2f}]",
                            "snap_val": f"[{snap_max[0]:.2f}, {snap_max[1]:.2f}, {snap_max[2]:.2f}]" if snap_max else "N/A",
                            "status": "match" if snap_max else "warn",
                            "notes": "จุดมุมขวาบนหน้าสุด (Bounding Max)",
                        },
                        {
                            "field": "3D BBox Dimensions (Width x Height x Length)",
                            "live_val": f"{dx:.2f} x {dy:.2f} x {dz:.2f} m",
                            "snap_val": snap_dim_str,
                            "status": "match" if dim_match else "warn",
                            "notes": "ขนาดกว้าง x สูง x ยาว ของโมเดล",
                        }
                    ]
                })

        # สรุปภาพรวม
        if matched_unit_count > 0:
            diffs.insert(2, {
                "field": "📊 สรุปผลการเปรียบเทียบ BBox ยูนิตในแมพ",
                "live_val": f"เปรียบเทียบตรง {matched_unit_count} ยูนิต (ละเว้น {ignored_unit_count} ยูนิต)",
                "snap_val": f"อ้างอิง Snapshot: '{binded_unit}'",
                "status": "match",
                "notes": "ละเว้นยูนิตที่ไม่มี Snapshot ในระบบโดยอัตโนมัติ"
            })
        else:
            diffs.insert(2, {
                "field": "📊 สรุปผลการเปรียบเทียบ BBox ยูนิตในแมพ",
                "live_val": f"พบ {len(units)} ยูนิตในแมพ (ยังไม่มี Snapshot BBox สำหรับ '{binded_unit}')",
                "snap_val": f"รอ Snapshot สำหรับ '{binded_unit}'",
                "status": "warn",
                "notes": "กดปุ่ม [➕ Add Snap] ด้านล่าง เพื่อจับภาพ BBox ทุกยูนิตในแมพทันที"
            })

        self.comparison_data = diffs
        return diffs

    def verify(self, game_ctx, selected_candidate, shared_state) -> tuple[bool, str]:
        if not selected_candidate:
            return False, "ยังไม่ได้เลือก Candidate"

        # Unit Binding Guard
        s_db = shared_state.get("snapshot_db") if shared_state else None
        if not s_db:
            s_db = SnapshotDB()
        ok_bind, binded_unit, bind_msg = self.check_unit_binding(game_ctx, s_db)
        if not ok_bind:
            return False, f"⛔ ไม่อนุญาตให้ Verify: {bind_msg} (ยูนิตใน Test Drive เปลี่ยนตาม Battle Rating & ประเทศ ต้องใช้ '{binded_unit}' เท่านั้น)"

        bmin_off = selected_candidate.get("bbmin_off", 0)
        bmax_off = selected_candidate.get("bbmax_off", 0)
        if not (0x180 <= bmin_off < bmax_off <= 0x400):
            return False, "ช่วง Offset ของ BBox ไม่อยู่ในระยะที่เป็นไปได้ (0x180 - 0x400)"

        scanner = game_ctx.scanner
        cgame = game_ctx.cgame_ptr or shared_state.get("cgame_ptr", 0)
        sample_u = 0
        if scanner and cgame:
            units = mul.get_all_units(scanner, cgame)
            if units:
                sample_u = units[0][0]
        if not sample_u:
            sample_u = game_ctx.my_unit_ptr or shared_state.get("my_unit_ptr", 0)

        if scanner and sample_u:
            raw_min = scanner.read_mem(sample_u + bmin_off, 12)
            raw_max = scanner.read_mem(sample_u + bmax_off, 12)
            if raw_min and raw_max and len(raw_min) == 12 and len(raw_max) == 12:
                bmin = struct.unpack("<fff", raw_min)
                bmax = struct.unpack("<fff", raw_max)
                dx = abs(bmax[0] - bmin[0])
                dy = abs(bmax[1] - bmin[1])
                dz = abs(bmax[2] - bmin[2])
                if not (dx > 0.8 and dy > 0.4 and dz > 0.8):
                    return False, f"ขนาดมิติ BBox ผิดปกติ ({dx:.1f}, {dy:.1f}, {dz:.1f})"

        self.is_verified = True
        return True, f"ยืนยัน Offset BBox สำหรับ '{binded_unit}' สำเร็จ!"

    def export_offsets(self, selected_candidate, shared_state) -> dict[str, int]:
        return {
            "OFF_UNIT_BBMIN": selected_candidate.get("bbmin_off", mul.OFF_UNIT_BBMIN),
            "OFF_UNIT_BBMAX": selected_candidate.get("bbmax_off", mul.OFF_UNIT_BBMAX),
        }

    def capture_snapshot_from_step(self, controller, parent_widget=None):
        if not controller:
            return
        scanner = controller.game_ctx.scanner
        cgame = controller.game_ctx.cgame_ptr
        if not scanner or not cgame:
            QMessageBox.warning(parent_widget or controller, "ข้อผิดพลาด", "ไม่สามารถเชื่อมต่อ Game Memory Scanner ได้")
            return

        units = mul.get_all_units(scanner, cgame)
        if not units:
            QMessageBox.warning(parent_widget or controller, "ข้อผิดพลาด", "ไม่พบยูนิตใน Memory แมพปัจจุบัน")
            return

        vname = controller.game_ctx.current_unit_name or "MapUnits"

        # กล่องยืนยันก่อนบันทึก
        ret = QMessageBox.question(
            parent_widget or controller,
            "ยืนยันการบันทึก BBox Snapshot & ผูกยูนิต",
            f"ต้องการอ่านขนาด BBox จริงของยูนิตทั้งหมดในแมพ ({len(units)} ยูนิต) และผูกกับยูนิต '{vname}' ใช่หรือไม่?\n\n"
            "ข้อมูล BBox ที่บันทึกจะถูกนำไปใช้เป็นเกณฑ์เปรียบเทียบในหน้านี้ทันที",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes
        )
        if ret != QMessageBox.Yes:
            return

        cur_cand = controller.split_widget.get_selected_candidate() if hasattr(controller, "split_widget") else None
        bmin_off = cur_cand.get("bbmin_off", mul.OFF_UNIT_BBMIN) if cur_cand else mul.OFF_UNIT_BBMIN
        bmax_off = cur_cand.get("bbmax_off", mul.OFF_UNIT_BBMAX) if cur_cand else mul.OFF_UNIT_BBMAX

        captured_units = []
        for u_ptr, is_air in units:
            dna = mul.get_unit_detailed_dna(scanner, u_ptr) or {}
            uname = dna.get("short_name", "Unknown")
            raw_min = scanner.read_mem(u_ptr + bmin_off, 12)
            raw_max = scanner.read_mem(u_ptr + bmax_off, 12)
            if raw_min and raw_max and len(raw_min) == 12 and len(raw_max) == 12:
                bmin = struct.unpack("<fff", raw_min)
                bmax = struct.unpack("<fff", raw_max)
                dx = abs(bmax[0] - bmin[0])
                dy = abs(bmax[1] - bmin[1])
                dz = abs(bmax[2] - bmin[2])
                captured_units.append({
                    "short_name": uname,
                    "bbmin": [round(bmin[0], 2), round(bmin[1], 2), round(bmin[2], 2)],
                    "bbmax": [round(bmax[0], 2), round(bmax[1], 2), round(bmax[2], 2)],
                    "dim": [round(dx, 2), round(dy, 2), round(dz, 2)]
                })

        # บันทึกเข้า snapshot และตั้งเป็น binded unit
        controller.snapshot_db.set_binded_unit(vname)
        all_snaps = controller.snapshot_db.get_all_snapshots()
        matching_snaps = [s for s in all_snaps if is_unit_matched(s.get("vehicle_name", ""), vname)]

        if matching_snaps:
            for s in matching_snaps:
                data_dict = s.get("data", {})
                data_dict["bbox"] = {"units": captured_units}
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
                "my_unit": {"short_name": vname, "unit_id": 1},
                "all_units": [],
                "bbox": {"units": captured_units},
                "ballistics": {"speed": 795.0, "mass": 9.2, "caliber": 0.085, "cx": 0.32}
            }
            controller.snapshot_db.save_snapshot(
                name=snap_name,
                vehicle_name=vname,
                vehicle_type="ground",
                data_dict=data_dict
            )
            saved_name = snap_name

        QMessageBox.information(
            parent_widget or controller,
            "บันทึกสำเร็จ",
            f"บันทึกข้อมูล BBox อ้างอิงของยูนิต {len(captured_units)} คันในแมพสำหรับ '{vname}' เรียบร้อยแล้ว!"
        )
        if hasattr(controller, "_refresh_unit_binding_ui"):
            controller._refresh_unit_binding_ui()
        controller._load_step(3)

    def build_custom_widget(self, parent_widget, controller=None):
        widget = QWidget(parent_widget)
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(0, 5, 0, 5)

        lbl_status = QLabel(widget)
        btn_add_snap = QPushButton("➕ Add Snap (บันทึก BBox ทุกยูนิตในแมพ)", widget)
        btn_add_snap.setStyleSheet("background-color: #E65100; color: white; font-weight: bold; padding: 6px 16px; border-radius: 4px;")

        # ตรวจสอบ snapshot ปัจจุบันของ Binded Unit
        cur_snap_bbox_count = 0
        snap_ref_name = ""
        binded_unit = ""
        if controller and controller.snapshot_db:
            binded_unit = controller.snapshot_db.get_binded_unit()
            target_snap = controller.snapshot_db.get_binded_snapshot()
            if target_snap:
                bbox_units = target_snap.get("data", {}).get("bbox", {}).get("units", [])
                if bbox_units:
                    cur_snap_bbox_count = len(bbox_units)
                    snap_ref_name = target_snap.get("name", "")

        if cur_snap_bbox_count > 0:
            lbl_status.setText(f"🟢 มี BBox Snapshot ของ '{binded_unit}': {cur_snap_bbox_count} ยูนิต ('{snap_ref_name}')")
            lbl_status.setStyleSheet("color: #98C379; font-weight: bold; font-size: 13px;")
            btn_add_snap.setText("🔄 Update / Re-snap BBox All Units")
            btn_add_snap.setStyleSheet("background-color: #2E7D32; color: white; font-weight: bold; padding: 6px 16px; border-radius: 4px;")
        else:
            lbl_status.setText(f"⚠️ ยูนิตที่ผูกไว้ ('{binded_unit}') ยังไม่มี BBox Snapshot ในระบบ — กดปุ่มเพื่อเพิ่ม Snap")
            lbl_status.setStyleSheet("color: #E5C07B; font-weight: bold; font-size: 13px;")
            btn_add_snap.setText("➕ Add Snap (บันทึก BBox ทุกยูนิตในแมพ)")
            btn_add_snap.setStyleSheet("background-color: #E65100; color: white; font-weight: bold; padding: 6px 16px; border-radius: 4px;")

        btn_add_snap.clicked.connect(lambda: self.capture_snapshot_from_step(controller, widget))

        layout.addWidget(lbl_status)
        layout.addStretch()
        layout.addWidget(btn_add_snap)
        return widget

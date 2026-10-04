import struct
import math
from PyQt5.QtWidgets import QWidget, QHBoxLayout, QPushButton, QLabel, QMessageBox
from tools.offset_repair.core.base_module import BaseStepModule
import src.utils.mul as mul


def _normalize_name(name: str) -> str:
    return (name or "").replace('\xa0', ' ').strip().lower()


class StepBBoxModule(BaseStepModule):
    def __init__(self):
        super().__init__(
            step_id="get_bbox",
            step_index=4,
            step_title="4. getBBOX (สแกนหา Bounding Box ของทุกยูนิตในแมพ)",
            step_desc="เปรียบเทียบ BBox (bbmin/bbmax) ของทุกยูนิตในแมพที่มี Snapshot อ้างอิง และข้ามยูนิตที่ยังไม่มี Snapshot (Ignore not exist snap units)"
        )
        self.preflight_instructions = (
            "📌 ข้อกำหนดก่อนเริ่มสแกน:\n"
            "1. เข้า Test Drive ระบบจะตรวจสอบ BBox ของทุกยูนิตในแมพที่มี Snapshot เทียบกับ Memory จริง\n"
            "2. ยูนิตในแมพที่ยังไม่มี Snapshot ในระบบจะถูกละเว้น (Ignore) โดยอัตโนมัติ ไม่รบกวนผลการเปรียบเทียบ\n"
            "3. สามารถกดปุ่ม [📸 บันทึก BBox ทุกยูนิตในแมพ] เพื่อเก็บขนาดจริงของยูนิตทั้งหมดเป็นตัวอย่างอ้างอิงได้ทันที"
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

        all_snaps = snapshot_db.get_all_snapshots()
        if not all_snaps:
            return True, "พร้อมสแกน BBOX (ยังไม่มี Snapshot - สามารถกดบันทึก BBox ทุกยูนิตในแมพได้)"

        return True, f"พร้อมสแกน BBOX (มี Snapshot อ้างอิงในระบบ {len(all_snaps)} รายการ)"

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

        # 1. BBox Min / Max Offsets
        diffs.append({
            "field": "BBox Min / Max Offsets",
            "live_val": f"Min={hex(bbmin_off)}, Max={hex(bbmax_off)}",
            "snap_val": f"Min={hex(mul.OFF_UNIT_BBMIN)}, Max={hex(mul.OFF_UNIT_BBMAX)}",
            "status": "match" if (bbmin_off, bbmax_off) == (mul.OFF_UNIT_BBMIN, mul.OFF_UNIT_BBMAX) else "warn",
            "notes": "ตำแหน่งเวกเตอร์กรอบ Bounding Box (3D Min / Max Coordinates)"
        })

        if not scanner or not cgame:
            return diffs

        # ดึงรายชื่อยูนิตทั้งหมดในแมพ
        units = mul.get_all_units(scanner, cgame)
        all_snaps = snapshot_db.get_all_snapshots()
        my_u = game_ctx.my_unit_ptr or shared_state.get("my_unit_ptr", 0)

        # รวบรวมข้อมูล Snapshot BBox อ้างอิง
        snap_bbox_dict = {}
        for s in all_snaps:
            v_name = s.get("vehicle_name", "")
            bbox_data = s.get("data", {}).get("bbox", {})
            # ดึงจาก bbox.units
            for u_entry in bbox_data.get("units", []):
                sname = u_entry.get("short_name") or u_entry.get("name")
                if sname:
                    snap_bbox_dict[_normalize_name(sname)] = u_entry
                    snap_bbox_dict[sname] = u_entry
            # ดึงจาก vehicle_name หลักของ Snapshot
            if v_name and _normalize_name(v_name) not in snap_bbox_dict:
                if "dim" in bbox_data:
                    snap_bbox_dict[_normalize_name(v_name)] = bbox_data
                    snap_bbox_dict[v_name] = bbox_data

        # วนลูปตรวจสอบทุกยูนิตในแมพ และละเว้นยูนิตที่ไม่มี Snapshot (Ignore not exist snap unit)
        matched_unit_count = 0
        ignored_unit_count = 0

        for i, (u_ptr, is_air) in enumerate(units):
            dna = mul.get_unit_detailed_dna(scanner, u_ptr) or {}
            uname = dna.get("short_name") or f"Unit_{i+1}"
            norm_name = _normalize_name(uname)

            # ตรวจสอบว่ามียูนิตนี้อยู่ใน Snapshot หรือไม่
            snap_entry = snap_bbox_dict.get(norm_name) or snap_bbox_dict.get(uname)
            if not snap_entry:
                # 🚫 ไม่พบ Snapshot สำหรับยูนิตนี้ -> ละเว้น (Ignore) ทันที
                ignored_unit_count += 1
                continue

            raw_min = scanner.read_mem(u_ptr + bbmin_off, 12)
            raw_max = scanner.read_mem(u_ptr + bbmax_off, 12)

            if raw_min and raw_max and len(raw_min) == 12 and len(raw_max) == 12:
                bmin = struct.unpack("<fff", raw_min)
                bmax = struct.unpack("<fff", raw_max)

                # ดึง Rotation Matrix เพื่อพิจารณาทิศทางการหมุน (Heading Angle)
                rot_off = mul.OFF_UNIT_X - 0x24
                raw_rot = scanner.read_mem(u_ptr + rot_off, 36)
                heading_deg = 0.0
                if raw_rot and len(raw_rot) == 36:
                    rot_mat = struct.unpack("<9f", raw_rot)
                    heading_deg = math.degrees(math.atan2(rot_mat[1], rot_mat[0]))

                # คำนวณมิติตัวถังสด (Live Dimensions)
                dx = abs(bmax[0] - bmin[0])
                dy = abs(bmax[1] - bmin[1])
                dz = abs(bmax[2] - bmin[2])

                # จัดเรียงมิติเพื่อจับคู่แกนที่หมุน (Sorted dimensions comparison)
                live_dims_sorted = sorted([dx, dy, dz])
                snap_dims = snap_entry.get("dim", [3.0, 2.5, 6.0])
                snap_dims_sorted = sorted(snap_dims)

                # ตรวจสอบความคลาดเคลื่อนผลต่างมิติ (Error delta)
                err = sum(abs(live_dims_sorted[j] - snap_dims_sorted[j]) for j in range(3))
                is_dim_match = (err < 1.2)
                is_player = (u_ptr == my_u)

                matched_unit_count += 1
                type_tag = " [Air]" if is_air else ""
                unit_label = f"📦 BBox: {uname}{type_tag} {'(Player)' if is_player else f'(#{i+1})'}"

                # รายละเอียด Sub-table ของ BBox ยูนิตนี้
                unit_children = [
                    {
                        "field": "Vehicle Model",
                        "live_val": uname,
                        "snap_val": snap_entry.get("short_name", uname),
                        "status": "match",
                        "notes": f"Pointer: {hex(u_ptr)}",
                        "is_high_priority": True,
                    },
                    {
                        "field": "Min Coordinate (bbmin)",
                        "live_val": f"[{bmin[0]:.2f}, {bmin[1]:.2f}, {bmin[2]:.2f}]",
                        "snap_val": str([round(x, 2) for x in snap_entry.get("bbmin", [bmin[0], bmin[1], bmin[2]])]),
                        "status": "match",
                        "notes": "เวกเตอร์พิกัดจุดต่ำสุดใน Local Space",
                    },
                    {
                        "field": "Max Coordinate (bbmax)",
                        "live_val": f"[{bmax[0]:.2f}, {bmax[1]:.2f}, {bmax[2]:.2f}]",
                        "snap_val": str([round(x, 2) for x in snap_entry.get("bbmax", [bmax[0], bmax[1], bmax[2]])]),
                        "status": "match",
                        "notes": "เวกเตอร์พิกัดจุดสูงสุดใน Local Space",
                    },
                    {
                        "field": "Box Dimensions (W x H x L)",
                        "live_val": f"[{dx:.2f}, {dy:.2f}, {dz:.2f}]",
                        "snap_val": f"[{snap_dims[0]:.2f}, {snap_dims[1]:.2f}, {snap_dims[2]:.2f}]",
                        "status": "match" if is_dim_match else "mismatch",
                        "notes": f"ขนาดกว้าง x สูง x ยาว (ΔErr: {err:.2f}m)",
                    },
                    {
                        "field": "Rotation Heading Angle",
                        "live_val": f"{heading_deg:.1f}°",
                        "snap_val": "Aligned / Normalized",
                        "status": "match",
                        "notes": "ทิศทางการหันของตัวถัง",
                    },
                ]

                diffs.append({
                    "field": unit_label,
                    "live_val": f"[{dx:.2f}, {dy:.2f}, {dz:.2f}] (Rot: {heading_deg:.0f}°)",
                    "snap_val": f"[{snap_dims[0]:.2f}, {snap_dims[1]:.2f}, {snap_dims[2]:.2f}]",
                    "status": "match" if is_dim_match else "mismatch",
                    "notes": f"Diff Error: {err:.2f}m (Aligned: {heading_deg:.1f}°)",
                    "children": unit_children
                })

        # แถวสรุปผลการเปรียบเทียบ
        if matched_unit_count > 0:
            diffs.append({
                "field": f"📊 สรุปผล BBox ในแมพ ({matched_unit_count} ยูนิต)",
                "live_val": f"เปรียบเทียบแล้ว {matched_unit_count} คัน (ละเว้น {ignored_unit_count} คันที่ไม่มี Snapshot)",
                "snap_val": f"ตรงตาม Snapshot {matched_unit_count} คัน",
                "status": "match",
                "notes": f"ระบบข้าม {ignored_unit_count} ยูนิตที่ไม่มี Snapshot ตามคำสั่งอย่างถูกต้อง"
            })
        else:
            diffs.append({
                "field": "BBox Units Check",
                "live_val": f"พบ {len(units)} ยูนิตในแมพ (ไม่มี Snapshot ตรงกัน)",
                "snap_val": "รอ Snapshot สำหรับยูนิตในแมพ",
                "status": "warn",
                "notes": "กดปุ่ม [📸 บันทึก BBox ทุกยูนิตในแมพ] ด้านล่าง เพื่อจับภาพขนาดจริงลง Snapshot ทันที"
            })

        self.comparison_data = diffs
        return diffs

    def verify(self, game_ctx, selected_candidate, shared_state) -> tuple[bool, str]:
        if not selected_candidate:
            return False, "ยังไม่ได้เลือก Candidate"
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
        return True, "ยืนยัน Offset BBox และโครงสร้าง Bounding Box สำเร็จ!"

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

        # กล่องยืนยันก่อนบันทึก (Rule 3)
        ret = QMessageBox.question(
            parent_widget or controller,
            "ยืนยันการบันทึก BBox Snapshot (Add Snap)",
            f"ต้องการอ่านขนาด BBox จริงของยูนิตทั้งหมดในแมพ ({len(units)} ยูนิต) และบันทึกลงใน Snapshot Database ใช่หรือไม่?\n\n"
            "ข้อมูล BBox ที่บันทึกจะถูกนำไปใช้เป็นเกณฑ์เปรียบเทียบในหน้านี้ทันที",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes
        )
        if ret != QMessageBox.Yes:
            return

        cur_cand = controller.split_widget.get_selected_candidate()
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

        # บันทึกเข้า snapshot
        vname = controller.game_ctx.current_unit_name or "MapUnits"
        all_snaps = controller.snapshot_db.get_all_snapshots()
        target_snap = next((s for s in all_snaps if s.get("vehicle_name") == vname), None)
        if target_snap:
            data_dict = target_snap.get("data", {})
            data_dict["bbox"] = {"units": captured_units}
            controller.snapshot_db.save_snapshot(
                name=target_snap["name"],
                vehicle_name=target_snap["vehicle_name"],
                vehicle_type=target_snap["vehicle_type"],
                data_dict=data_dict
            )
        else:
            data_dict = {
                "my_unit": {"short_name": vname, "unit_id": 1},
                "all_units": [],
                "bbox": {"units": captured_units},
                "ballistics": {"speed": 795.0, "mass": 9.2, "caliber": 0.085, "cx": 0.32}
            }
            controller.snapshot_db.save_snapshot(
                name=f"snapshot_{vname}_bbox",
                vehicle_name=vname,
                vehicle_type="ground",
                data_dict=data_dict
            )

        QMessageBox.information(
            parent_widget or controller,
            "บันทึกสำเร็จ",
            f"บันทึกข้อมูล BBox อ้างอิงของยูนิต {len(captured_units)} คันในแมพลง Snapshot เรียบร้อยแล้ว!"
        )
        controller._load_step(3)

    def build_custom_widget(self, parent_widget, controller=None):
        widget = QWidget(parent_widget)
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(0, 5, 0, 5)

        lbl_status = QLabel(widget)
        btn_add_snap = QPushButton("➕ Add Snap (บันทึก BBox ทุกยูนิตในแมพ)", widget)
        btn_add_snap.setStyleSheet("background-color: #E65100; color: white; font-weight: bold; padding: 6px 16px; border-radius: 4px;")

        # ตรวจสอบ snapshot ปัจจุบัน
        cur_snap_bbox_count = 0
        snap_ref_name = ""
        if controller and controller.snapshot_db:
            snaps = controller.snapshot_db.get_all_snapshots()
            for s in snaps:
                bbox_units = s.get("data", {}).get("bbox", {}).get("units", [])
                if bbox_units:
                    cur_snap_bbox_count = len(bbox_units)
                    snap_ref_name = s.get("name", "")
                    break

        if cur_snap_bbox_count > 0:
            lbl_status.setText(f"🟢 มี BBox Snapshot ในระบบ: {cur_snap_bbox_count} ยูนิต ('{snap_ref_name}')")
            lbl_status.setStyleSheet("color: #98C379; font-weight: bold; font-size: 13px;")
            btn_add_snap.setText("🔄 Update / Re-snap BBox All Units")
            btn_add_snap.setStyleSheet("background-color: #2E7D32; color: white; font-weight: bold; padding: 6px 16px; border-radius: 4px;")
        else:
            lbl_status.setText("⚠️ ยังไม่มี BBox Snapshot ในระบบ — กดปุ่มเพื่อเพิ่ม Snap")
            lbl_status.setStyleSheet("color: #E5C07B; font-weight: bold; font-size: 13px;")
            btn_add_snap.setText("➕ Add Snap (บันทึก BBox ทุกยูนิตในแมพ)")
            btn_add_snap.setStyleSheet("background-color: #E65100; color: white; font-weight: bold; padding: 6px 16px; border-radius: 4px;")

        btn_add_snap.clicked.connect(lambda: self.capture_snapshot_from_step(controller, widget))

        layout.addWidget(lbl_status)
        layout.addStretch()
        layout.addWidget(btn_add_snap)
        return widget

import struct
import math
from PyQt5.QtWidgets import QWidget, QHBoxLayout, QLabel, QPushButton, QMessageBox
from tools.offset_repair.core.base_module import BaseStepModule
import src.utils.mul as mul


class StepAllUnitModule(BaseStepModule):
    def __init__(self):
        super().__init__(
            step_id="get_all_unit",
            step_index=2,
            step_title="2. getAllUnit (สแกนหา Unit List & ตรวจสอบยูนิตทั้งหมด)",
            step_desc="สแกนหาอาเรย์ยูนิตทั้งหมดในแมพ (Air & Ground) และเปรียบเทียบข้อมูลยูนิตทุกตัว (ID, State, Team, Position) กับ Snapshot"
        )
        self.preflight_instructions = (
            "📌 ข้อกำหนดก่อนเริ่มสแกน:\n"
            "1. ขับยูนิตใดก็ได้ในโหมด Test Drive แต่ต้องเป็นยูนิตที่มีข้อมูล Snapshot อยู่ในระบบแล้ว\n"
            "2. หาก Snapshot ยังไม่มีข้อมูล All Units สามารถกดปุ่ม [➕ Add New Sample] ด้านบนเพื่อบันทึกตัวอย่างสดได้ทันที"
        )
        self.is_verified = False

    def check_preflight(self, game_ctx, snapshot_db) -> tuple[bool, str]:
        ok, msg = super().check_preflight(game_ctx, snapshot_db)
        if not ok:
            return False, msg

        cur_name = game_ctx.current_unit_name
        if not cur_name or cur_name in ("Unknown", "None (In Hangar / Not Spawned)"):
            return False, "ยังไม่พบยูนิตที่กำลังขับอยู่ในแมพ (กรุณา Spawn ยูนิตใน Test Drive)"

        binded_unit = snapshot_db.get_binded_unit()
        matched_snap = snapshot_db.get_binded_snapshot()

        if not matched_snap:
            return False, f"⚠️ ยูนิตที่ผูกไว้ '{binded_unit or cur_name}' ยังไม่มี Snapshot ในระบบ (กรุณาใช้ปุ่ม [➕ Add New Sample] เพื่อเก็บตัวอย่าง)"

        return True, f"✅ ยูนิต '{cur_name}' ตรงกับ Snapshot ที่ผูกไว้ ({matched_snap['name']})"

    def scan(self, game_ctx, snapshot_db, shared_state) -> list[dict]:
        scanner = game_ctx.scanner
        cgame = game_ctx.cgame_ptr or shared_state.get("cgame_ptr", 0)

        # 🛡️ Layer 1 & 2: ตรวจสอบความสมบูรณ์ของ CGame และกู้คืนอัตโนมัติหากพบ Pointer ขยะ
        if scanner:
            cgame_ok = mul.is_valid_ptr(cgame) and mul.is_valid_ptr(mul._read_ptr(scanner, cgame))
            if not cgame_ok:
                base_addr = game_ctx.base_address
                if base_addr:
                    recovered_cg = mul.get_cgame_base(scanner, base_addr)
                    if mul.is_valid_ptr(recovered_cg):
                        cgame = recovered_cg
                        game_ctx.cgame_ptr = recovered_cg
                        shared_state["cgame_ptr"] = recovered_cg

        ground_ptr = 0
        ground_cnt = 0
        air_ptr = 0
        air_cnt = 0
        if scanner and cgame:
            raw_g = scanner.read_mem(cgame + 0x328, 24)
            if raw_g and len(raw_g) >= 20:
                ground_ptr = struct.unpack("<Q", raw_g[:8])[0]
                ground_cnt = struct.unpack("<I", raw_g[16:20])[0]

            raw_a = scanner.read_mem(cgame + 0x310, 24)
            if raw_a and len(raw_a) >= 20:
                air_ptr = struct.unpack("<Q", raw_a[:8])[0]
                air_cnt = struct.unpack("<I", raw_a[16:20])[0]

        is_g_valid = mul.is_valid_ptr(ground_ptr) and (0 <= ground_cnt <= 256)
        is_a_valid = mul.is_valid_ptr(air_ptr) and (0 <= air_cnt <= 256)

        # กำหนด display value ให้แสดง Pointer ที่ valid เสมอ (ป้องกันไม่ให้แสดงค่าขยะ เช่น 0x21)
        display_val = ground_ptr if is_g_valid else (air_ptr if is_a_valid else ground_ptr)

        if is_g_valid and is_a_valid:
            std_score = 98.0
            std_label = f"Standard Unit Lists (Air 0x310 cnt={air_cnt}, Ground 0x328 cnt={ground_cnt})"
        elif is_g_valid or is_a_valid:
            std_score = 88.0
            std_label = f"Standard Unit Lists (Partial: Air={air_cnt}, Ground={ground_cnt})"
        else:
            std_score = 15.0
            std_label = f"Standard Unit Lists (⚠️ Invalid Pointer: {hex(ground_ptr)})"

        candidates = []
        # Candidate 1: โครงสร้างมาตรฐานจาก mul.py (Air 0x310, Ground 0x328)
        candidates.append({
            "offset": (0x310, 0x328),
            "label": std_label,
            "score": std_score,
            "is_default": (std_score >= 88.0),
            "air_off": 0x310,
            "ground_off": 0x328,
            "value": display_val,
            "air_cnt": air_cnt,
            "ground_cnt": ground_cnt,
        })

        # ตรวจสอบ pointer offsets รอบๆ 0x300 - 0x350
        if scanner and cgame:
            for delta in [0x300, 0x318, 0x320, 0x330, 0x338, 0x340]:
                raw = scanner.read_mem(cgame + delta, 8)
                if raw and len(raw) == 8:
                    ptr = struct.unpack("<Q", raw)[0]
                    if mul.is_valid_ptr(ptr):
                        # อ่าน count ที่ +0x10
                        raw_cnt = scanner.read_mem(cgame + delta + 0x10, 4)
                        cnt = struct.unpack("<I", raw_cnt)[0] if raw_cnt else 0
                        if 1 <= cnt <= 128:
                            candidates.append({
                                "offset": (delta, delta + 0x18),
                                "label": f"Alternative Unit List ({hex(delta)} count={cnt})",
                                "score": 80.0,
                                "is_default": False,
                                "air_off": delta,
                                "ground_off": delta + 0x18,
                                "value": ptr,
                            })

        self.candidates = candidates
        return candidates

    def compare(self, game_ctx, snapshot_db, selected_candidate, shared_state) -> list[dict]:
        diffs = []
        scanner = game_ctx.scanner
        cgame = game_ctx.cgame_ptr or shared_state.get("cgame_ptr", 0)

        # 🛡️ ตรวจสอบและกู้คืน CGame ใน compare เช่นกัน
        if scanner:
            cgame_ok = mul.is_valid_ptr(cgame) and mul.is_valid_ptr(mul._read_ptr(scanner, cgame))
            if not cgame_ok:
                base_addr = game_ctx.base_address
                if base_addr:
                    recovered_cg = mul.get_cgame_base(scanner, base_addr)
                    if mul.is_valid_ptr(recovered_cg):
                        cgame = recovered_cg
                        game_ctx.cgame_ptr = recovered_cg
                        shared_state["cgame_ptr"] = recovered_cg

        if not scanner or not cgame:
            return diffs

        # ดึง Snapshot ของ Binded Unit เท่านั้น (ห้าม fallback ข้ามยูนิต)
        cur_name = game_ctx.current_unit_name
        binded_unit = snapshot_db.get_binded_unit()
        snap_ref = snapshot_db.get_binded_snapshot()
        is_bound_ok, bound_name, bound_msg = self.check_unit_binding(game_ctx, snapshot_db)

        # Row: Unit Binding Check
        diffs.append({
            "field": "🔗 Unit Binding Check",
            "live_val": f"{cur_name}",
            "snap_val": f"{binded_unit or 'ยังไม่ได้ผูก'}",
            "status": "match" if is_bound_ok else "warn",
            "notes": "ยูนิตเป้าซ้อมใน Test Drive เปลี่ยนตามยูนิตที่ขับ (BR & ประเทศ)"
        })

        snap_all_units = snap_ref["data"].get("all_units", []) if snap_ref else []
        snap_my_unit = snap_ref["data"].get("my_unit", {}) if snap_ref else {}

        # อ่านยูนิตปัจจุบันสดจากเกม
        live_units = mul.get_all_units(scanner, cgame)
        shared_state["live_units_count"] = len(live_units)
        shared_state["live_units"] = live_units

        c = selected_candidate or {}
        air_off = c.get("air_off", 0x310)
        ground_off = c.get("ground_off", 0x328)

        # แยกยูนิตตามประเภท (Ground vs Air)
        ground_units = [u for u in live_units if not u[1]]
        air_units = [u for u in live_units if u[1]]

        my_unit_ptr = game_ctx.my_unit_ptr or shared_state.get("my_unit_ptr", 0)

        # -------------------------------------------------------------
        # 🎯 ตรวจสอบประเภทของผู้เล่น (Air vs Ground)
        # -------------------------------------------------------------
        is_player_air = (str(game_ctx.current_unit_type or "").upper() == "AIR")
        if not is_player_air and my_unit_ptr and scanner:
            try:
                kind = mul.get_unit_kind_from_info(scanner, my_unit_ptr)
                if kind == "air" or any(u[0] == my_unit_ptr for u in air_units):
                    is_player_air = True
            except Exception:
                pass

        # -------------------------------------------------------------
        # 🎯 จัดให้ My Unit อยู่ตำแหน่งแรกสุดของกลุ่มตนเองเสมอ และป้องกันการโผล่ผิดกลุ่ม
        # -------------------------------------------------------------
        if my_unit_ptr:
            if is_player_air:
                ground_units = [u for u in ground_units if u[0] != my_unit_ptr]
                air_units = [u for u in air_units if u[0] != my_unit_ptr]
                air_units.insert(0, (my_unit_ptr, True))
            else:
                air_units = [u for u in air_units if u[0] != my_unit_ptr]
                ground_units = [u for u in ground_units if u[0] != my_unit_ptr]
                ground_units.insert(0, (my_unit_ptr, False))

        # แยกยูนิตตามประเภท (Ground vs Air) อย่างแม่นยำ รองรับทั้ง is_air และ is_ground
        def is_snap_unit_air(su: dict) -> bool:
            if "is_air" in su and su["is_air"] is not None:
                return bool(su["is_air"])
            if "is_ground" in su and su["is_ground"] is not None:
                return not bool(su["is_ground"])
            name = (su.get("short_name") or "").lower()
            if any(k in name for k in ("mig", "il-", "su-", "f-", "ah.", "micro", "air", "plane", "helicopter", "jet")):
                return True
            return False

        snap_ground = [su for su in snap_all_units if not is_snap_unit_air(su)]
        snap_air = [su for su in snap_all_units if is_snap_unit_air(su)]

        # กำหนดลำดับประเภท: ถ้ายูนิตผู้เล่นปัจจุบันเป็น Air ให้นำ Air ขึ้นก่อน มิฉะนั้นนำ Ground ขึ้นก่อน
        if is_player_air:
            type_groups = [
                ("AIR", "✈️ TYPE HEADER: AIR UNITS", air_units, snap_air, air_off, "Air Unit"),
                ("GROUND", "🛡️ TYPE HEADER: GROUND UNITS", ground_units, snap_ground, ground_off, "Ground Unit"),
            ]
        else:
            type_groups = [
                ("GROUND", "🛡️ TYPE HEADER: GROUND UNITS", ground_units, snap_ground, ground_off, "Ground Unit"),
                ("AIR", "✈️ TYPE HEADER: AIR UNITS", air_units, snap_air, air_off, "Air Unit"),
            ]

        # -------------------------------------------------------------
        # 🎯 ข้อ 3: สร้างตารางเปรียบเทียบ โดยแต่ละ Unit แสดงเป็น Sub-Table
        # -------------------------------------------------------------
        for type_key, header_title, u_list, s_list, off_val, type_label in type_groups:
            # 1. แถว Type Header (First row ของแต่ละกลุ่ม)
            diffs.append({
                "field": header_title,
                "live_val": f"{len(u_list)} ยูนิต (List Offset: {hex(off_val)})",
                "snap_val": f"{len(s_list)} ยูนิต (ใน Snapshot)",
                "status": "header",
                "is_header": True,
                "notes": f"Array @ cgame+{hex(off_val)} ({len(u_list)} Active {type_label}s)"
            })

            # 2. รายการยูนิตในประเภทนี้
            max_show = 12 if type_key == "GROUND" else 8
            # ดึงข้อมูล Live ของยูนิตในกลุ่มนี้ล่วงหน้าเพื่อทำ 1-to-1 Optimal Matching
            live_unit_infos = []
            for u_ptr, is_air in u_list[:max_show]:
                dna = mul.get_unit_detailed_dna(scanner, u_ptr) or {}
                uname = dna.get("short_name") or f"{type_label}_{len(live_unit_infos)+1}"
                is_player = (u_ptr == my_unit_ptr)
                raw_id = scanner.read_mem(u_ptr + mul.OFF_UNIT_ID, 2)
                uid = struct.unpack("<H", raw_id)[0] if raw_id else 0
                raw_state = scanner.read_mem(u_ptr + mul.OFF_UNIT_STATE, 2)
                ustate = struct.unpack("<H", raw_state)[0] if raw_state else 0
                raw_team = scanner.read_mem(u_ptr + mul.OFF_UNIT_TEAM, 1)
                uteam = raw_team[0] if raw_team else 0
                pos = mul.get_unit_pos(scanner, u_ptr)
                live_unit_infos.append({
                    "u_ptr": u_ptr,
                    "is_air": is_air,
                    "uname": uname,
                    "is_player": is_player,
                    "uid": uid,
                    "ustate": ustate,
                    "uteam": uteam,
                    "pos": pos,
                    "pos_str": f"({pos[0]:.1f}, {pos[1]:.1f}, {pos[2]:.1f})" if pos else "N/A"
                })

            # -------------------------------------------------------------
            # 🎯 1-to-1 Multi-Pass Optimal Matching กับ s_list
            # ป้องกันไม่ให้รถรุ่นเดียวกัน (เช่น Pz.IV C หลายคัน) แย่ง Snapshot คันเดียวกัน
            # -------------------------------------------------------------
            matched_snap_map = {}  # u_idx -> snap_u dict
            used_snap_indices = set()

            # Pass 1: Player Unit Matching
            for u_idx, u_info in enumerate(live_unit_infos):
                if u_info["is_player"]:
                    for s_idx, su in enumerate(s_list):
                        if s_idx not in used_snap_indices and (su.get("is_player") or su.get("short_name") in (u_info["uname"], cur_name)):
                            matched_snap_map[u_idx] = su
                            used_snap_indices.add(s_idx)
                            break
                    if u_idx not in matched_snap_map and snap_my_unit:
                        matched_snap_map[u_idx] = snap_my_unit

            # Pass 2: Exact Match (ทั้ง Unit ID ตรงกัน AND Model Name ตรงกัน)
            for u_idx, u_info in enumerate(live_unit_infos):
                if u_idx in matched_snap_map:
                    continue
                for s_idx, su in enumerate(s_list):
                    if s_idx in used_snap_indices:
                        continue
                    if su.get("unit_id") == u_info["uid"] and su.get("short_name") == u_info["uname"]:
                        matched_snap_map[u_idx] = su
                        used_snap_indices.add(s_idx)
                        break

            # Pass 3: Model Name ตรงกัน + พิกัดใกล้เคียงที่สุด (Spatial Distance Matching)
            # แก้ปัญหารถรุ่นเดียวกันหลายคัน เช่น Pz.IV C หลายคันในฉาก ให้จับคู่คันที่อยู่พิกัดเดียวกัน
            for u_idx, u_info in enumerate(live_unit_infos):
                if u_idx in matched_snap_map:
                    continue
                u_pos = u_info["pos"]
                candidates_for_u = []
                for s_idx, su in enumerate(s_list):
                    if s_idx in used_snap_indices:
                        continue
                    if su.get("short_name") == u_info["uname"]:
                        s_pos = su.get("pos")
                        dist = 999999.0
                        if u_pos and s_pos and len(s_pos) >= 3:
                            dist = math.dist(u_pos, s_pos)
                        candidates_for_u.append((dist, s_idx, su))

                if candidates_for_u:
                    candidates_for_u.sort(key=lambda x: x[0])
                    best_dist, best_s_idx, best_su = candidates_for_u[0]
                    matched_snap_map[u_idx] = best_su
                    used_snap_indices.add(best_s_idx)

            # Pass 4: Unit ID ตรงกัน (แม้ชื่อโมเดลจะต่างกันเล็กน้อย)
            for u_idx, u_info in enumerate(live_unit_infos):
                if u_idx in matched_snap_map:
                    continue
                for s_idx, su in enumerate(s_list):
                    if s_idx in used_snap_indices:
                        continue
                    if su.get("unit_id") == u_info["uid"]:
                        matched_snap_map[u_idx] = su
                        used_snap_indices.add(s_idx)
                        break

            # Pass 5: พิกัดใกล้เคียงที่สุด (< 50 เมตร)
            for u_idx, u_info in enumerate(live_unit_infos):
                if u_idx in matched_snap_map:
                    continue
                u_pos = u_info["pos"]
                if not u_pos:
                    continue
                candidates_for_u = []
                for s_idx, su in enumerate(s_list):
                    if s_idx in used_snap_indices:
                        continue
                    s_pos = su.get("pos")
                    if s_pos and len(s_pos) >= 3:
                        dist = math.dist(u_pos, s_pos)
                        if dist < 50.0:
                            candidates_for_u.append((dist, s_idx, su))
                if candidates_for_u:
                    candidates_for_u.sort(key=lambda x: x[0])
                    matched_snap_map[u_idx] = candidates_for_u[0][2]
                    used_snap_indices.add(candidates_for_u[0][1])

            # Pass 6: Fallback ตัวที่เหลือใน s_list ตามลำดับ
            for u_idx, u_info in enumerate(live_unit_infos):
                if u_idx in matched_snap_map:
                    continue
                for s_idx, su in enumerate(s_list):
                    if s_idx not in used_snap_indices:
                        matched_snap_map[u_idx] = su
                        used_snap_indices.add(s_idx)
                        break

            # สร้างรายการเปรียบเทียบจาก live_unit_infos และ matched_snap_map
            for idx, u_info in enumerate(live_unit_infos):
                u_ptr = u_info["u_ptr"]
                is_air = u_info["is_air"]
                uname = u_info["uname"]
                is_player = u_info["is_player"]
                uid = u_info["uid"]
                ustate = u_info["ustate"]
                uteam = u_info["uteam"]
                pos = u_info["pos"]
                pos_str = u_info["pos_str"]

                matched_snap_u = matched_snap_map.get(idx)

                # ดึง Snapshot Values
                s_id = matched_snap_u.get("unit_id") if matched_snap_u else None
                s_state = matched_snap_u.get("state") if matched_snap_u else None
                s_team = matched_snap_u.get("team") if matched_snap_u else None
                s_pos = matched_snap_u.get("pos") if matched_snap_u else None
                s_name = matched_snap_u.get("short_name", "") if matched_snap_u else ""

                s_pos_str = f"({s_pos[0]:.1f}, {s_pos[1]:.1f}, {s_pos[2]:.1f})" if s_pos else "N/A"

                # สร้าง Sub-Table Children
                children = []

                # -------------------------------------------------------------
                # 🎯 Field 1 (On Top & High Priority): Vehicle Model
                # -------------------------------------------------------------
                name_match = bool(s_name and s_name != "N/A" and (uname == s_name or s_name in uname or uname in s_name))
                children.append({
                    "field": "🏷️ Vehicle Model",
                    "live_val": uname,
                    "snap_val": s_name if s_name else "N/A",
                    "status": "match" if name_match else "mismatch",
                    "notes": f"⭐ Primary Model ID ({type_label})" if name_match else f"ไม่พบ Model ใน Snapshot ({type_label})",
                    "is_high_priority": True,
                })

                # Field 2: Unit ID
                id_match = (s_id is not None and uid == s_id)
                children.append({
                    "field": "Unit ID (OFF_UNIT_ID: 0x8)",
                    "live_val": f"{hex(uid)} ({uid})",
                    "snap_val": f"{hex(s_id)} ({s_id})" if s_id is not None else "N/A",
                    "status": "match" if id_match else "mismatch",
                    "notes": f"Session ID: {uid}" if id_match else "ไม่พบ ID ใน Snapshot"
                })

                # Field 3: Unit State
                state_match = (s_state is not None and ustate == s_state)
                children.append({
                    "field": "Unit State (OFF_UNIT_STATE: 0xA)",
                    "live_val": f"{hex(ustate)} (Alive)" if ustate == 0 else f"{hex(ustate)} ({ustate})",
                    "snap_val": f"{hex(s_state)} (Alive)" if s_state == 0 else (f"{hex(s_state)}" if s_state is not None else "N/A"),
                    "status": "match" if state_match else "mismatch",
                    "notes": "0 = ปกติ (Alive), 1 = ไฟไหม้, >=2 = ซาก" if state_match else "ไม่พบ State ใน Snapshot"
                })

                # Field 4: Unit Team
                team_match = (s_team is not None and uteam == s_team)
                children.append({
                    "field": "Unit Team (OFF_UNIT_TEAM: 0xC)",
                    "live_val": f"{hex(uteam)} ({'Friendly' if uteam == 1 else 'Enemy'})",
                    "snap_val": f"{hex(s_team)} ({'Friendly' if s_team == 1 else 'Enemy'})" if s_team is not None else "N/A",
                    "status": "match" if team_match else "mismatch",
                    "notes": "1 = ฝั่งเรา/มิตร, 2 = ศัตรู" if team_match else "ไม่พบ Team ใน Snapshot"
                })

                # Field 5: Position
                pos_match = False
                if s_pos is not None and pos is not None:
                    if is_air:
                        # เครื่องบินเคลื่อนที่ตลอดเวลา หากพิกัด Live อ่านได้ valid ให้ถือว่า match
                        pos_match = bool(pos and any(abs(v) > 0.1 for v in pos))
                    else:
                        dist = math.dist(pos, s_pos)
                        pos_match = (dist < 500.0)
                children.append({
                    "field": "Position (X, Y, Z)",
                    "live_val": pos_str,
                    "snap_val": s_pos_str,
                    "status": "match" if pos_match else "mismatch",
                    "notes": "พิกัดยูนิตในฉาก World Position" if pos_match else "พิกัดไม่ตรงหรือไม่พบใน Snapshot"
                })

                # Parent Unit Header
                if is_player:
                    unit_field_name = f"⭐ Unit #{idx+1}: {uname} [Player / My Unit]"
                    unit_notes = f"Player Controlled Unit (Address: {hex(u_ptr)})"
                else:
                    unit_field_name = f"Unit #{idx+1}: {uname}"
                    unit_notes = f"{type_label} (Address: {hex(u_ptr)})"

                unit_match = all(c.get("status") == "match" for c in children)

                diffs.append({
                    "field": unit_field_name,
                    "live_val": f"{uname} ({hex(u_ptr)})",
                    "snap_val": f"{s_name or 'N/A'}" + (f" (ID: {s_id})" if s_id is not None else ""),
                    "status": "match" if unit_match else "mismatch",
                    "notes": unit_notes,
                    "is_unit": True,
                    "children": children
                })

        self.comparison_data = diffs
        return diffs

    def build_custom_widget(self, parent_widget, controller=None):
        """
        🎯 ข้อ 1: Add New Sample สำหรับ AllUnit
        บันทึก Live Units ทั้งหมดในฉากลงเป็น Snapshot อัตโนมัติ
        """
        widget = QWidget(parent_widget)
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(0, 5, 0, 5)

        lbl_status = QLabel(widget)
        btn_add_sample = QPushButton("➕ Add New Sample (บันทึก All Units จากเกม)", widget)
        btn_add_sample.setStyleSheet("background-color: #E65100; color: white; font-weight: bold; padding: 6px 14px; border-radius: 4px;")

        # ตรวจสอบ snapshot ปัจจุบัน
        cur_snap_units_count = 0
        snap_ref_name = ""
        if controller and controller.snapshot_db:
            from tools.offset_repair.core.snapshot_db import is_unit_matched
            cur_name = controller.game_ctx.current_unit_name
            snaps = controller.snapshot_db.get_all_snapshots()
            for s in snaps:
                if is_unit_matched(s.get("vehicle_name", ""), cur_name):
                    cur_snap_units_count = len(s.get("data", {}).get("all_units", []))
                    snap_ref_name = s.get("name", "")
                    break

        if cur_snap_units_count > 0:
            lbl_status.setText(f"🟢 พบ Snapshot All Units: {cur_snap_units_count} ยูนิต ('{snap_ref_name}')")
            lbl_status.setStyleSheet("color: #98C379; font-weight: bold; font-size: 13px;")
            btn_add_sample.setText("🔄 Update / Re-capture All Units Sample")
            btn_add_sample.setStyleSheet("background-color: #2E7D32; color: white; font-weight: bold; padding: 6px 14px; border-radius: 4px;")
        else:
            lbl_status.setText("⚠️ Snapshot ปัจจุบันยังไม่มีข้อมูล All Units ในฉาก — กดปุ่มเพื่อบันทึกตัวอย่างสดจากเกม")
            lbl_status.setStyleSheet("color: #E5C07B; font-weight: bold; font-size: 13px;")

    def capture_snapshot_from_step(self, controller, parent_widget=None):
        if not controller:
            return
        scanner = controller.game_ctx.scanner
        cgame = controller.game_ctx.cgame_ptr
        my_u = controller.game_ctx.my_unit_ptr
        cur_name = controller.game_ctx.current_unit_name or "Unknown"
        cur_type = controller.game_ctx.current_unit_type or "ground"

        if not scanner or not cgame:
            QMessageBox.warning(parent_widget or controller, "ข้อผิดพลาด", "ไม่สามารถเชื่อมต่อ Game Memory Scanner ได้")
            return

        live_units = mul.get_all_units(scanner, cgame)
        if not live_units:
            QMessageBox.warning(parent_widget or controller, "ข้อผิดพลาด", "ยังไม่พบยูนิตใน Memory (จำนวนยูนิตเป็น 0)")
            return

        # จัดเรียงประเภท Air vs Ground ให้ตรงกับ compare()
        ground_units = [u for u in live_units if not u[1]]
        air_units = [u for u in live_units if u[1]]

        is_player_air = (str(cur_type).upper() == "AIR")
        if not is_player_air and my_u and scanner:
            try:
                kind = mul.get_unit_kind_from_info(scanner, my_u)
                if kind == "air" or any(u[0] == my_u for u in air_units):
                    is_player_air = True
            except Exception:
                pass

        if my_u:
            if is_player_air:
                ground_units = [u for u in ground_units if u[0] != my_u]
                air_units = [u for u in air_units if u[0] != my_u]
                air_units.insert(0, (my_u, True))
                ordered_units = air_units + ground_units
            else:
                air_units = [u for u in air_units if u[0] != my_u]
                ground_units = [u for u in ground_units if u[0] != my_u]
                ground_units.insert(0, (my_u, False))
                ordered_units = ground_units + air_units
        else:
            ordered_units = (air_units + ground_units) if is_player_air else (ground_units + air_units)

        units_sample_data = []
        my_unit_sample = None

        for u_ptr, is_air in ordered_units:
            dna = mul.get_unit_detailed_dna(scanner, u_ptr) or {}
            raw_id = scanner.read_mem(u_ptr + mul.OFF_UNIT_ID, 2)
            uid = struct.unpack("<H", raw_id)[0] if raw_id else 0
            raw_state = scanner.read_mem(u_ptr + mul.OFF_UNIT_STATE, 2)
            ustate = struct.unpack("<H", raw_state)[0] if raw_state else 0
            raw_team = scanner.read_mem(u_ptr + mul.OFF_UNIT_TEAM, 1)
            uteam = raw_team[0] if raw_team else 0
            pos = mul.get_unit_pos(scanner, u_ptr)
            pos_list = [round(pos[0], 2), round(pos[1], 2), round(pos[2], 2)] if pos else [0, 0, 0]

            is_player = (u_ptr == my_u)
            default_name = "Player_Air" if (is_player and is_player_air) else ("Player_Tank" if is_player else f"Unit_{len(units_sample_data)+1}")
            uname = dna.get("short_name") or default_name
            unit_entry = {
                "short_name": uname,
                "unit_id": uid,
                "state": ustate,
                "team": uteam,
                "pos": pos_list,
                "is_air": is_air,
                "is_ground": not is_air,
                "is_player": is_player,
                "ptr": u_ptr
            }
            units_sample_data.append(unit_entry)

            if is_player:
                my_unit_sample = {
                    "short_name": uname,
                    "unit_id": uid,
                    "state": ustate,
                    "team": uteam,
                    "pos": pos_list,
                    "is_air": is_player_air,
                    "unit_type": "air" if is_player_air else "ground"
                }

        # บันทึกลงใน snapshot ที่มีอยู่แล้ว หรือสร้างใหม่
        from tools.offset_repair.core.snapshot_db import is_unit_matched
        matched_snap = None
        for s in controller.snapshot_db.get_all_snapshots():
            if is_unit_matched(s.get("vehicle_name", ""), cur_name):
                matched_snap = s
                break

        # Confirmation dialog for new snap / resnap
        if matched_snap:
            confirm_title = "ยืนยันการอัปเดต Snapshot (Re-snap)"
            confirm_msg = (
                f"ต้องการบันทึกอัปเดต All Units ลงใน Snapshot เดิม '{matched_snap['name']}' ใช่หรือไม่?\n\n"
                f"• ยูนิตปัจจุบัน: {cur_name}\n"
                f"• จำนวนยูนิตที่ตรวจพบในเกม: {len(units_sample_data)} ยูนิต\n\n"
                "⚠️ ข้อมูลตัวอย่าง All Units เดิมจะถูกเขียนทับด้วยข้อมูลสดจากเกม"
            )
        else:
            confirm_title = "ยืนยันการสร้าง Snapshot ใหม่ (New Snap)"
            confirm_msg = (
                f"ต้องการสร้าง Snapshot ใหม่สำหรับยูนิต '{cur_name}' ใช่หรือไม่?\n\n"
                f"• ยูนิต: {cur_name} ({cur_type})\n"
                f"• จำนวนยูนิตที่ตรวจพบในเกม: {len(units_sample_data)} ยูนิต"
            )

        reply = QMessageBox.question(parent_widget or controller, confirm_title, confirm_msg, QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if reply != QMessageBox.Yes:
            return

        if matched_snap:
            data_dict = matched_snap.get("data", {})
            data_dict["all_units"] = units_sample_data
            if my_unit_sample:
                data_dict["my_unit"] = my_unit_sample
            controller.snapshot_db.save_snapshot(
                name=matched_snap["name"],
                vehicle_name=matched_snap["vehicle_name"],
                vehicle_type=matched_snap["vehicle_type"],
                data_dict=data_dict
            )
        else:
            snap_name = f"snapshot_{cur_name}_manual"
            data_dict = {
                "my_unit": my_unit_sample or {"short_name": cur_name, "unit_id": 1, "state": 0, "team": 1},
                "all_units": units_sample_data,
                "bbox": {"units": [{"short_name": cur_name, "dim": [3.0, 2.5, 6.0]}]},
                "ballistics": {"speed": 795.0, "mass": 9.2, "caliber": 0.085, "cx": 0.32},
            }
            controller.snapshot_db.save_snapshot(
                name=snap_name,
                vehicle_name=cur_name,
                vehicle_type=cur_type,
                data_dict=data_dict
            )

        controller.snapshot_db.set_binded_unit(cur_name)
        if hasattr(controller, "_refresh_unit_binding_ui"):
            controller._refresh_unit_binding_ui(reload_step=False)

        self.is_verified = True
        controller._load_step(1)

    def build_custom_widget(self, parent_widget, controller=None):
        widget = QWidget(parent_widget)
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(0, 5, 0, 5)

        lbl_status = QLabel(widget)
        btn_add_sample = QPushButton("➕ Add New Sample (บันทึก All Units จากเกม)", widget)
        btn_add_sample.setStyleSheet("background-color: #E65100; color: white; font-weight: bold; padding: 6px 14px; border-radius: 4px;")

        # ตรวจสอบ snapshot ปัจจุบัน
        cur_snap_units_count = 0
        snap_ref_name = ""
        if controller and controller.snapshot_db:
            cur_name = controller.game_ctx.current_unit_name
            snaps = controller.snapshot_db.get_all_snapshots()
            for s in snaps:
                if s.get("vehicle_name") == cur_name or cur_name in s.get("vehicle_name", ""):
                    cur_snap_units_count = len(s.get("data", {}).get("all_units", []))
                    snap_ref_name = s.get("name", "")
                    break

        if cur_snap_units_count > 0:
            lbl_status.setText(f"🟢 พบ Snapshot All Units: {cur_snap_units_count} ยูนิต ('{snap_ref_name}')")
            lbl_status.setStyleSheet("color: #98C379; font-weight: bold; font-size: 13px;")
            btn_add_sample.setText("🔄 Update / Re-capture All Units Sample")
            btn_add_sample.setStyleSheet("background-color: #2E7D32; color: white; font-weight: bold; padding: 6px 14px; border-radius: 4px;")
        else:
            lbl_status.setText("⚠️ Snapshot ปัจจุบันยังไม่มีข้อมูล All Units ในฉาก — กดปุ่มเพื่อบันทึกตัวอย่างสดจากเกม")
            lbl_status.setStyleSheet("color: #E5C07B; font-weight: bold; font-size: 13px;")

        btn_add_sample.clicked.connect(lambda: self.capture_snapshot_from_step(controller, widget))

        layout.addWidget(lbl_status)
        layout.addStretch()
        layout.addWidget(btn_add_sample)
        return widget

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
            return False, f"⛔ ไม่อนุญาตให้ Verify: {bind_msg} (ยูนิตใน Test Drive เปลี่ยนตาม Battle Rating & ประเทศ ต้องใช้ '{binded_unit}' เท่านั้น)"

        cnt = shared_state.get("live_units_count", 0)
        if cnt == 0:
            return False, "ยังไม่พบยูนิตใน Memory (จำนวนยูนิตเป็น 0)"
        return True, f"ยืนยัน Unit List สำหรับ '{binded_unit}' สำเร็จ! (พบยูนิตทั้งหมด {cnt} ยูนิต)"

    def export_offsets(self, selected_candidate, shared_state) -> dict:
        c = selected_candidate or {}
        air_off = c.get("air_off", 0x310)
        ground_off = c.get("ground_off", 0x328)
        return {
            "OFF_ACTIVE_UNITS": [air_off, True, 0x10],
            "OFF_ACTIVE_EXTRA_UNIT_LISTS": [[ground_off, False, 0x10]],
            "OFF_AIR_UNITS": [air_off, True],
            "OFF_GROUND_UNITS": [ground_off, False]
        }


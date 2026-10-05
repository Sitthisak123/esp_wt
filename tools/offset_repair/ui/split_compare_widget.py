from PyQt5.QtWidgets import (
    QWidget, QHBoxLayout, QVBoxLayout, QGroupBox, QComboBox,
    QTableWidget, QTableWidgetItem, QLabel, QHeaderView, QSplitter,
    QTreeWidget, QTreeWidgetItem, QPushButton
)
from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QColor, QFont


class SplitCompareWidget(QWidget):
    """
    Split-View Widget สำหรับแสดงผลข้อมูลในแต่ละขั้นตอน:
    - ซ้ายมือ: รายการ Candidate Offsets + Score (%) + Dropdown / Tree Sub-Table เลือกค่า
    - ขวามือ: ตารางเปรียบเทียบ Field-by-Field ของ Live Unit vs Snapshot (ไฮไลต์ สีเขียว/แดง)
    """
    candidateChanged = pyqtSignal(dict)
    addSnapRequested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.candidates = []
        self.comparison_data = []
        self.grouped_candidates = []
        self.current_candidate = None
        self.flat_candidates_map = []
        self._block_sync = False
        self.is_analysis_mode = False
        self._init_ui()

    def _init_ui(self):
        main_layout = QHBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)

        splitter = QSplitter(Qt.Horizontal)

        # ===================================================
        # ฝั่งซ้าย: Candidate Offsets & Manual Dropdown Selector
        # ===================================================
        left_group = QGroupBox("🔍 Candidate Offsets (ผลการสแกน)")
        left_layout = QVBoxLayout(left_group)
        left_layout.setContentsMargins(10, 15, 10, 10)

        dropdown_layout = QHBoxLayout()
        lbl_select = QLabel("เลือก Offset:", self)
        lbl_select.setStyleSheet("font-weight: bold; color: #61AFEF;")
        self.combo_candidates = QComboBox(self)
        self.combo_candidates.currentIndexChanged.connect(self._on_combo_changed)
        dropdown_layout.addWidget(lbl_select)
        dropdown_layout.addWidget(self.combo_candidates, 1)
        left_layout.addLayout(dropdown_layout)

        # ตาราง Candidate (Hierarchical Tree Sub-Table: ลบ No. ออก เหลือ Offset, Match Score, Value, Status)
        self.table_candidates = QTreeWidget(self)
        self.table_candidates.setColumnCount(4)
        self.table_candidates.setHeaderLabels(["Offset", "Match Score", "Value", "Status"])
        self.table_candidates.header().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table_candidates.header().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.table_candidates.header().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table_candidates.header().setSectionResizeMode(3, QHeaderView.Stretch)
        self.table_candidates.setSelectionBehavior(QTreeWidget.SelectRows)
        self.table_candidates.currentItemChanged.connect(self._on_tree_item_selected)
        self.table_candidates.setStyleSheet("""
            QTreeWidget {
                background-color: #21252B;
                color: #ABB2BF;
                border: 1px solid #3E4451;
                border-radius: 4px;
                outline: none;
                font-size: 12px;
            }
            QTreeWidget::item {
                padding: 4px 2px;
                border-bottom: 1px solid #282C34;
            }
            QTreeWidget::item:selected {
                background-color: #2C3847;
                color: #FFFFFF;
            }
            QTreeWidget::item:hover {
                background-color: #252A32;
            }
            QHeaderView::section {
                background-color: #1E2227;
                color: #61AFEF;
                font-weight: bold;
                padding: 5px;
                border: 1px solid #282C34;
            }
        """)
        left_layout.addWidget(self.table_candidates)

        # ข้อมูลสรุปของ Candidate ที่เลือก
        self.lbl_candidate_desc = QLabel("ยังไม่ได้เลือก Candidate", self)
        self.lbl_candidate_desc.setStyleSheet("color: #ABB2BF; font-size: 11px;")
        self.lbl_candidate_desc.setWordWrap(True)
        left_layout.addWidget(self.lbl_candidate_desc)

        # ===================================================
        # ฝั่งขวา: Field-by-Field Comparison Table
        # ===================================================
        right_group = QGroupBox("📊 Snapshot Comparison (เปรียบเทียบข้อมูลยูนิต)")
        right_layout = QVBoxLayout(right_group)
        right_layout.setContentsMargins(10, 15, 10, 10)

        # Header bar with Add Snap button
        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 4)
        lbl_hint = QLabel("เปรียบเทียบข้อมูล Live ในเกมกับ Snapshot อ้างอิง", self)
        lbl_hint.setStyleSheet("color: #7F848E; font-size: 11px;")
        header_row.addWidget(lbl_hint)
        header_row.addStretch()

        self.btn_add_snap = QPushButton("➕ Add Snap", self)
        self.btn_add_snap.setCursor(Qt.PointingHandCursor)
        self.btn_add_snap.setStyleSheet("background-color: #E65100; color: white; font-weight: bold; padding: 4px 12px; border-radius: 4px; font-size: 11px;")
        self.btn_add_snap.setToolTip("บันทึกตัวอย่าง Snapshot สดจากเกมสำหรับขั้นตอนนี้")
        self.btn_add_snap.clicked.connect(self.addSnapRequested.emit)
        header_row.addWidget(self.btn_add_snap)

        right_layout.addLayout(header_row)

        # ตาราง Comparison (Hierarchical Tree Sub-Table)
        self.table_diff = QTreeWidget(self)
        self.table_diff.setColumnCount(5)
        self.table_diff.setHeaderLabels(["Field Name", "Live Value (ในเกม)", "Snapshot Value", "สถานะ", "หมายเหตุ"])
        self.table_diff.header().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table_diff.header().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.table_diff.header().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table_diff.header().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.table_diff.header().setSectionResizeMode(4, QHeaderView.Stretch)
        self.table_diff.setStyleSheet("""
            QTreeWidget {
                background-color: #21252B;
                color: #ABB2BF;
                border: 1px solid #3E4451;
                border-radius: 4px;
                outline: none;
                font-size: 12px;
            }
            QTreeWidget::item {
                padding: 4px 2px;
                border-bottom: 1px solid #282C34;
            }
            QTreeWidget::item:selected {
                background-color: #2C3847;
                color: #FFFFFF;
            }
            QTreeWidget::item:hover {
                background-color: #252A32;
            }
            QHeaderView::section {
                background-color: #1E2227;
                color: #61AFEF;
                font-weight: bold;
                padding: 5px;
                border: 1px solid #282C34;
            }
        """)
        right_layout.addWidget(self.table_diff)

        # สรุปคะแนนการเทียบ
        self.lbl_diff_summary = QLabel("พร้อมแสดงข้อมูลการเปรียบเทียบ", self)
        self.lbl_diff_summary.setStyleSheet("font-weight: bold; color: #98C379;")
        right_layout.addWidget(self.lbl_diff_summary)

        # Add to splitter
        splitter.addWidget(left_group)
        splitter.addWidget(right_group)
        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 6)

        main_layout.addWidget(splitter)

    def _extract_candidate_val(self, c: dict):
        val = c.get("value")
        if val is None:
            for k in ("cgame_ptr", "my_unit_ptr", "target_addr", "cam_ptr", "cam_p", "mov_ptr", "ptr", "array_ptr", "dat_controlled_unit"):
                if k in c and c[k]:
                    val = c[k]
                    break
        if val is None:
            return None, "-"
        if isinstance(val, int) and not isinstance(val, bool):
            return hex(val).lower(), hex(val)
        return str(val).strip().lower(), str(val)

    def _format_offset(self, off):
        if isinstance(off, (list, tuple)):
            return ", ".join(hex(x) if isinstance(x, int) else str(x) for x in off)
        elif isinstance(off, int):
            return hex(off)
        return str(off)

    @staticmethod
    def _is_na_value(val_str: str) -> bool:
        v = (val_str or "").strip().upper()
        return (
            v == "" or
            v == "N/A" or
            v.startswith("N/A ") or
            v.startswith("N/A(") or
            v.startswith("N/A (") or
            v == "-" or
            v == "NONE" or
            v.startswith("NONE ")
        )

    def set_candidates(self, candidates: list[dict]):
        self.candidates = candidates or []
        self.grouped_candidates = []
        self.current_candidate = None
        self._block_sync = True

        self.combo_candidates.clear()
        self.table_candidates.clear()

        if not self.candidates:
            self._block_sync = False
            self.lbl_candidate_desc.setText("⚠️ ไม่พบ Candidate สำหรับขั้นตอนนี้")
            return

        # 1. จัดกลุ่ม Candidates ตาม Value
        from collections import defaultdict
        groups_dict = defaultdict(list)
        for idx, c in enumerate(self.candidates):
            v_key, v_disp = self._extract_candidate_val(c)
            if v_key is None or v_disp == "-":
                k = f"_single_{idx}"
            else:
                k = v_key
            groups_dict[k].append(c)

        # 2. แยกกลุ่ม Multi (count > 1) และ Single (count == 1)
        multi_groups = []
        single_groups = []

        for k, c_list in groups_dict.items():
            # เรียงลำดับภายในกลุ่ม: is_default มาก่อน หรือคะแนนสูงสุด
            c_list.sort(key=lambda x: (not x.get("is_default", False), -x.get("score", 0.0)))
            count = len(c_list)
            max_score = max(x.get("score", 0.0) for x in c_list)
            has_default = any(x.get("is_default", False) for x in c_list)

            g_info = {
                "key": k,
                "candidates": c_list,
                "count": count,
                "max_score": max_score,
                "has_default": has_default,
            }
            if count > 1:
                multi_groups.append(g_info)
            else:
                single_groups.append(g_info)

        # 3. เรียงลำดับ: กลุ่มที่ซ้ำกัน (multi_groups) วางไว้ด้านบนสุด (on top)
        # เรียงตาม has_default มาก่อน, ตามด้วย max_score และ count
        multi_groups.sort(key=lambda g: (not g["has_default"], -g["max_score"], -g["count"]))

        # กลุ่มเดี่ยว (single_groups) เรียงตามคะแนน
        single_groups.sort(key=lambda g: (not g["has_default"], -g["max_score"]))

        # รวมเป็น grouped_candidates
        self.grouped_candidates = multi_groups + single_groups

        # 4. เติมข้อมูลลงใน combo_candidates ด้านบน และ table_candidates (QTreeWidget)
        self.flat_candidates_map = [] # list of (QTreeWidgetItem, cand)
        default_target_item = None

        for g in self.grouped_candidates:
            cands = g["candidates"]
            count = g["count"]
            is_special = (count > 1)
            max_score = g["max_score"]
            cur_c = cands[0] # Best candidate of group
            off_str = self._format_offset(cur_c.get("offset", 0))
            _, val_str = self._extract_candidate_val(cur_c)

            if is_special:
                # Parent Item (Special Row on top)
                parent_item = QTreeWidgetItem(self.table_candidates)
                parent_item.setText(0, f"👑 Group ({count} Offsets)")
                parent_item.setText(1, f"{max_score:.1f}% ⭐")
                parent_item.setText(2, f"{val_str} (x{count})")
                parent_item.setText(3, f"⭐ Consensus (x{count})")

                # Font & Colors
                font_bold = QFont("Segoe UI", 9, QFont.Bold)
                parent_item.setFont(0, font_bold)
                parent_item.setFont(1, font_bold)
                parent_item.setFont(2, QFont("Consolas", 9, QFont.Bold))
                parent_item.setFont(3, font_bold)

                parent_item.setForeground(0, QColor("#E5C07B")) # Gold
                parent_item.setForeground(1, QColor("#98C379")) # Green
                parent_item.setForeground(2, QColor("#61AFEF")) # Cyan
                parent_item.setForeground(3, QColor("#98C379")) # Green

                special_bg = QColor("#182A3E") # Dark Azure Navy
                for col in range(4):
                    parent_item.setBackground(col, special_bg)

                parent_item.setData(0, Qt.UserRole, cur_c)
                parent_item.setData(0, Qt.UserRole + 1, {"is_parent": True, "count": count, "val_str": val_str})

                # Sub-table (Child Items)
                for si, sc in enumerate(cands):
                    sc_off = self._format_offset(sc.get("offset", 0))
                    sc_score = sc.get("score", 0.0)
                    sc_def = sc.get("is_default", False)
                    sc_lbl = sc.get("label", "")

                    child_item = QTreeWidgetItem(parent_item)
                    child_item.setText(0, f"  ↳ {sc_off}")
                    child_item.setText(1, f"{sc_score:.1f}%")
                    child_item.setText(2, val_str)
                    child_item.setText(3, sc_lbl if sc_lbl else ("⭐ Recommended" if sc_def else "Alternative"))

                    child_item.setFont(0, QFont("Consolas", 9))
                    child_item.setFont(1, QFont("Segoe UI", 9, QFont.Bold))
                    child_item.setFont(2, QFont("Consolas", 9))
                    child_item.setFont(3, QFont("Segoe UI", 8))

                    child_item.setForeground(0, QColor("#DCDFE4"))
                    child_item.setForeground(1, QColor("#98C379") if sc_score >= 90 else QColor("#E5C07B"))
                    child_item.setForeground(2, QColor("#61AFEF"))
                    child_item.setForeground(3, QColor("#828997"))

                    sub_bg = QColor("#131E2A") # Slightly darker for nested sub-table
                    for col in range(4):
                        child_item.setBackground(col, sub_bg)

                    child_item.setData(0, Qt.UserRole, sc)
                    child_item.setData(0, Qt.UserRole + 1, {"is_parent": False, "parent_count": count, "val_str": val_str})

                    combo_lbl = f"👑 [Group x{count}] {sc_off} ({sc_score:.0f}%) | {sc_lbl[:32]}"
                    self.combo_candidates.addItem(combo_lbl, sc)
                    self.flat_candidates_map.append((child_item, sc))

                    if sc_def:
                        default_target_item = parent_item

                # Collapse / hide sub-table by default
                parent_item.setExpanded(False)

            else:
                # Regular Single Row (No sub-table)
                item = QTreeWidgetItem(self.table_candidates)
                item.setText(0, off_str)
                item.setText(1, f"{cur_c.get('score', 0):.1f}%")
                item.setText(2, val_str)
                is_def = cur_c.get("is_default", False)
                item.setText(3, "⭐ Recommended" if is_def else "Alternative")

                item.setFont(0, QFont("Consolas", 9))
                item.setFont(1, QFont("Segoe UI", 9, QFont.Bold))
                item.setFont(2, QFont("Consolas", 9))
                item.setFont(3, QFont("Segoe UI", 9))

                item.setForeground(0, QColor("#ABB2BF"))
                score = cur_c.get("score", 0.0)
                item.setForeground(1, QColor("#98C379") if score >= 90 else QColor("#E5C07B"))
                item.setForeground(2, QColor("#61AFEF"))
                item.setForeground(3, QColor("#98C379") if is_def else QColor("#828997"))

                item.setData(0, Qt.UserRole, cur_c)
                item.setData(0, Qt.UserRole + 1, {"is_parent": False, "parent_count": 1, "val_str": val_str})

                combo_lbl = f"{off_str} ({score:.0f}%) | Val: {val_str}" + (" [Default]" if is_def else "")
                self.combo_candidates.addItem(combo_lbl, cur_c)
                self.flat_candidates_map.append((item, cur_c))

                if is_def:
                    default_target_item = item

        self._block_sync = False

        # Select initial item: If no default_target_item found, pick the one with highest score
        if default_target_item is None and self.flat_candidates_map:
            best_pair = max(self.flat_candidates_map, key=lambda pair: pair[1].get("score", 0.0))
            default_target_item = best_pair[0]

        if default_target_item:
            self.table_candidates.setCurrentItem(default_target_item)

    def _on_tree_item_selected(self, current: QTreeWidgetItem, previous: QTreeWidgetItem):
        if self._block_sync or not current:
            return

        cand = current.data(0, Qt.UserRole)
        if not cand:
            return

        self.current_candidate = cand

        meta = current.data(0, Qt.UserRole + 1) or {}
        is_parent = meta.get("is_parent", False)
        count = meta.get("count" if is_parent else "parent_count", 1)
        val_str = meta.get("val_str", "")

        # ซิงก์กับ combo_candidates ด้านบน
        self._block_sync = True
        for i, (item, c) in enumerate(self.flat_candidates_map):
            if item == current or c == cand:
                self.combo_candidates.setCurrentIndex(i)
                break
        self._block_sync = False

        self._update_candidate_description(cand, is_parent=is_parent, count=count, val_str=val_str)
        self.candidateChanged.emit(cand)

    def _on_combo_changed(self, idx: int):
        if self._block_sync or idx < 0:
            return
        if 0 <= idx < len(self.flat_candidates_map):
            item, cand = self.flat_candidates_map[idx]
            self.current_candidate = cand
            self._block_sync = True
            self.table_candidates.setCurrentItem(item)
            self.table_candidates.scrollToItem(item)
            meta = item.data(0, Qt.UserRole + 1) or {}
            is_parent = meta.get("is_parent", False)
            count = meta.get("count" if is_parent else "parent_count", 1)
            val_str = meta.get("val_str", "")
            self._update_candidate_description(cand, is_parent=is_parent, count=count, val_str=val_str)
            self._block_sync = False
            self.candidateChanged.emit(cand)

    def _update_candidate_description(self, cand: dict, is_parent: bool = False, count: int = 1, val_str: str = ""):
        off_str = self._format_offset(cand.get("offset", 0))
        score = cand.get("score", 0.0)
        label = cand.get("label", "")
        if not val_str:
            _, val_str = self._extract_candidate_val(cand)

        if count > 1:
            if is_parent:
                title_badge = f"<b style='color:#E5C07B;'>👑 [Special Group: {count} Offsets ตรงกัน]</b>"
                sub_note = f"<i>(กำลังเลือกตัวหลักที่ดีที่สุดในกลุ่ม — สามารถคลิกเลือก Offset ย่อยใน Sub-Table ได้)</i>"
            else:
                title_badge = f"<b style='color:#61AFEF;'>↳ [Sub-Table Item ในกลุ่ม x{count}]</b>"
                sub_note = f"<i>(เลือกจาก Sub-Table)</i>"

            self.lbl_candidate_desc.setText(
                f"{title_badge} Value: <span style='color:#61AFEF; font-family:Consolas;'><b>{val_str}</b></span><br>"
                f"🎯 <b>เลือกใช้งาน:</b> Offset <span style='color:#98C379; font-family:Consolas;'><b>{off_str}</b></span> | "
                f"Score: <b>{score:.1f}%</b> | <b>{label}</b> {sub_note}"
            )
        else:
            self.lbl_candidate_desc.setText(
                f"Offset: <span style='color:#98C379; font-family:Consolas;'><b>{off_str}</b></span> | "
                f"Score: <b>{score:.1f}%</b> | "
                f"Value: <font color='#61AFEF'><b>{val_str}</b></font> | {label}"
            )

    def set_diff_header_labels(self, labels: list[str] = None):
        if labels and len(labels) == 5:
            self.table_diff.setHeaderLabels(labels)
        else:
            self.table_diff.setHeaderLabels(["Field Name", "Live Value (ในเกม)", "Snapshot Value", "สถานะ", "หมายเหตุ"])

    def set_analysis_mode(self, enabled: bool = True):
        self.is_analysis_mode = enabled

    def set_comparison_data(self, diff_rows: list[dict]):
        self.comparison_data = diff_rows or []
        self.table_diff.clear()

        match_count = 0
        total_count = 0

        for row_data in self.comparison_data:
            field = str(row_data.get("field", ""))
            live_val = str(row_data.get("live_val", ""))
            snap_val = str(row_data.get("snap_val", ""))
            status = row_data.get("status", "match").lower()
            notes = str(row_data.get("notes", ""))
            is_header = row_data.get("is_header", False) or status in ("header", "type_header")
            children = row_data.get("children", [])

            item = QTreeWidgetItem(self.table_diff)
            item.setText(0, field)
            item.setText(1, live_val)
            item.setText(2, snap_val)
            item.setText(4, notes)

            if is_header:
                h_text = row_data.get("status_text", "📌 TYPE HEADER")
                item.setText(3, h_text)
                header_bg = QColor("#182A3E")
                for col in range(5):
                    item.setBackground(col, header_bg)
                item.setFont(0, QFont("Segoe UI", 9, QFont.Bold))
                item.setFont(1, QFont("Consolas", 9, QFont.Bold))
                item.setForeground(0, QColor("#E5C07B"))
                item.setForeground(1, QColor("#61AFEF"))
                item.setForeground(3, QColor("#E5C07B"))
            elif children:
                if self.is_analysis_mode:
                    status_text = row_data.get("status_text", "📊 Analyzed")
                    fg_col = QColor(row_data.get("status_color", "#61AFEF"))
                else:
                    # Rule: when snap value is N/A its always mismatch
                    has_any_mismatch = any(
                        c.get("status", "match").lower() in ("mismatch", "warn") or self._is_na_value(str(c.get("snap_val", "")))
                        for c in children
                    )
                    if has_any_mismatch or self._is_na_value(snap_val):
                        status = "mismatch"
                    else:
                        status = "match"

                    status_text = "✅ Match" if status == "match" else ("❌ Mismatch" if status == "mismatch" else "⚠️ Warning")
                    fg_col = QColor("#98C379") if status == "match" else (QColor("#E06C75") if status == "mismatch" else QColor("#E5C07B"))

                item.setText(3, status_text)
                item.setForeground(3, fg_col)

                parent_bg = QColor("#1B232E")
                for col in range(5):
                    item.setBackground(col, parent_bg)
                item.setFont(0, QFont("Segoe UI", 9, QFont.Bold))
                item.setFont(1, QFont("Consolas", 9))
                item.setForeground(0, QColor("#E5C07B") if "Player" in field else QColor("#DCDFE4"))
                item.setForeground(1, QColor("#61AFEF"))

                # Add Sub-table rows (Child items)
                for c in children:
                    c_field = str(c.get("field", ""))
                    c_live = str(c.get("live_val", ""))
                    c_snap = str(c.get("snap_val", ""))
                    c_stat = str(c.get("status", "match")).lower()
                    c_notes = str(c.get("notes", ""))

                    total_count += 1
                    if self.is_analysis_mode:
                        c_stat_text = c.get("status_text", "✅ OK")
                        c_fg = QColor(c.get("status_color", "#98C379"))
                        match_count += 1
                    else:
                        # Rule: when snap value is N/A its always mismatch
                        if self._is_na_value(c_snap):
                            c_stat = "mismatch"

                        if c_stat == "match":
                            match_count += 1
                            c_stat_text = "✅ Match"
                            c_fg = QColor("#98C379")
                        elif c_stat == "mismatch":
                            c_stat_text = "❌ Mismatch"
                            c_fg = QColor("#E06C75")
                        else:
                            c_stat_text = "⚠️ Warning"
                            c_fg = QColor("#E5C07B")

                    is_high_priority = (
                        c.get("is_high_priority", False) or
                        "Vehicle Model" in c_field or
                        "High Priority" in c_field
                    )

                    child_item = QTreeWidgetItem(item)
                    prefix = "  ↳ ⭐ " if is_high_priority else "  ↳ "
                    child_item.setText(0, f"{prefix}{c_field}")
                    child_item.setText(1, c_live)
                    child_item.setText(2, c_snap)
                    child_item.setText(3, c_stat_text)
                    child_item.setText(4, c_notes)

                    if is_high_priority:
                        hi_bg = QColor("#1C2A3D")
                        for col in range(5):
                            child_item.setBackground(col, hi_bg)
                        child_item.setFont(0, QFont("Segoe UI", 9, QFont.Bold))
                        child_item.setFont(1, QFont("Consolas", 9, QFont.Bold))
                        child_item.setFont(2, QFont("Consolas", 9, QFont.Bold))
                        child_item.setFont(3, QFont("Segoe UI", 9, QFont.Bold))
                        child_item.setFont(4, QFont("Segoe UI", 9))
                        child_item.setForeground(0, QColor("#E5C07B"))
                        child_item.setForeground(1, QColor("#61AFEF"))
                        child_item.setForeground(2, QColor("#98C379") if c_stat == "match" else (QColor("#E06C75") if c_stat == "mismatch" else QColor("#E5C07B")))
                        child_item.setForeground(3, c_fg)
                        child_item.setForeground(4, QColor("#56B6C2"))
                    else:
                        sub_bg = QColor("#141A22")
                        for col in range(5):
                            child_item.setBackground(col, sub_bg)
                        child_item.setFont(0, QFont("Segoe UI", 9))
                        child_item.setFont(1, QFont("Consolas", 9))
                        child_item.setFont(2, QFont("Consolas", 9))
                        child_item.setForeground(0, QColor("#ABB2BF"))
                        child_item.setForeground(1, QColor("#61AFEF"))
                        child_item.setForeground(2, QColor("#98C379") if c_stat == "match" else (QColor("#E06C75") if c_stat == "mismatch" else QColor("#E5C07B")))
                        child_item.setForeground(3, c_fg)
                        child_item.setForeground(4, QColor("#828997"))

                # In analysis mode, expand by default so user sees all analysis immediately
                item.setExpanded(self.is_analysis_mode)
            else:
                total_count += 1
                if self.is_analysis_mode:
                    status_text = row_data.get("status_text", "✅ OK")
                    fg_color = QColor(row_data.get("status_color", "#98C379"))
                    match_count += 1
                else:
                    if self._is_na_value(snap_val):
                        status = "mismatch"

                    if status == "match":
                        match_count += 1
                        status_text = "✅ Match"
                        fg_color = QColor("#98C379")
                    elif status == "mismatch":
                        status_text = "❌ Mismatch"
                        fg_color = QColor("#E06C75")
                    else:
                        status_text = "⚠️ Warning"
                        fg_color = QColor("#E5C07B")

                item.setText(3, status_text)
                item.setForeground(3, fg_color)
                item.setFont(3, QFont("Segoe UI", 9, QFont.Bold))
                item.setFont(0, QFont("Segoe UI", 9))
                item.setFont(1, QFont("Consolas", 9))
                item.setFont(2, QFont("Consolas", 9))

        if self.is_analysis_mode:
            self.lbl_diff_summary.setText("📊 ผลการวิเคราะห์ Tickrate: วิเคราะห์ความถี่ครบทั้ง 5 ช่วงระยะทาง (Universal 0x24C0 ความถี่สูงสุด ~42.5 Hz)")
            self.lbl_diff_summary.setStyleSheet("font-weight: bold; color: #61AFEF;")
        elif total_count > 0:
            rate = (match_count / total_count) * 100.0
            color_str = "#98C379" if rate >= 80 else ("#E5C07B" if rate >= 50 else "#E06C75")
            self.lbl_diff_summary.setText(f"ผลการเทียบ: ตรงกัน {match_count}/{total_count} รายการ ({rate:.1f}%)")
            self.lbl_diff_summary.setStyleSheet(f"font-weight: bold; color: {color_str};")
        else:
            self.lbl_diff_summary.setText("ไม่มีข้อมูลสำหรับการเปรียบเทียบ")
            self.lbl_diff_summary.setStyleSheet("font-weight: bold; color: #ABB2BF;")
            self.lbl_diff_summary.setStyleSheet("font-weight: bold; color: #ABB2BF;")

    def get_selected_candidate(self):
        if self.current_candidate:
            return self.current_candidate
        cur_item = self.table_candidates.currentItem()
        if cur_item:
            cand = cur_item.data(0, Qt.UserRole)
            if cand:
                return cand
        idx = self.combo_candidates.currentIndex()
        if hasattr(self, "flat_candidates_map") and 0 <= idx < len(self.flat_candidates_map):
            return self.flat_candidates_map[idx][1]
        if self.candidates:
            return self.candidates[0]
        return None


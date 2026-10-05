import os
import sys
from PyQt5.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QPushButton,
    QLabel, QStackedWidget, QTableWidget, QTableWidgetItem, QHeaderView,
    QMessageBox, QStatusBar, QFrame, QDialog, QDialogButtonBox, QComboBox
)
from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtGui import QColor, QFont

from tools.offset_repair.ui.styles import DARK_THEME_QSS
from tools.offset_repair.ui.split_compare_widget import SplitCompareWidget
from tools.offset_repair.core.game_connection import GameContext
from tools.offset_repair.core.snapshot_db import SnapshotDB, is_unit_matched, normalize_unit_name
from tools.offset_repair.core.offset_exporter import OffsetExporter
import src.utils.mul as mul

# Import all 12 modules
from tools.offset_repair.modules.step_01_my_unit import StepMyUnitModule
from tools.offset_repair.modules.step_02_all_unit import StepAllUnitModule
from tools.offset_repair.modules.step_03_view import StepViewModule
from tools.offset_repair.modules.step_04_bbox import StepBBoxModule
from tools.offset_repair.modules.step_05_ballistics import StepBallisticsModule
from tools.offset_repair.modules.step_06_ground_mov import StepGroundMovementsModule
from tools.offset_repair.modules.step_07_air_transition import StepAirTransitionModule
from tools.offset_repair.modules.step_08_air_mov import StepAirMovementsModule
from tools.offset_repair.modules.step_09_get_tickrate import StepGetTickrateModule
from tools.offset_repair.modules.step_10_direct_ccip import StepDirectCCIPModule
from tools.offset_repair.modules.step_11_get_rockets import StepGetRocketsModule
from tools.offset_repair.modules.step_12_rocket import StepRocketStructModule


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Offset Repair Tool (Standalone GUI) — War Thunder Linux")
        self.resize(1280, 850)
        self.setStyleSheet(DARK_THEME_QSS)

        # Core Components
        self.game_ctx = GameContext()
        self.snapshot_db = SnapshotDB()
        self.offset_exporter = OffsetExporter()
        self.shared_state = {}
        self.collected_offsets = {}

        # Pipeline Modules
        self.modules = [
            StepMyUnitModule(),
            StepAllUnitModule(),
            StepViewModule(),
            StepBBoxModule(),
            StepBallisticsModule(),
            StepGroundMovementsModule(),
            StepAirTransitionModule(),
            StepAirMovementsModule(),
            StepGetTickrateModule(),
            StepDirectCCIPModule(),
            StepGetRocketsModule(),
            StepRocketStructModule(),
        ]
        self.current_step_idx = 0
        self.current_mode = "repair"  # "repair" or "snapshot"

        # Step Status Tracking
        self.step_completed = [False] * len(self.modules)
        self.step_failed = [False] * len(self.modules)
        self.max_unlocked_step = 0
        self.step_short_names = [
            "1. MyUnit", "2. AllUnits", "3. View", "4. BBox",
            "5. Ballistics", "6. GroundMov", "7. AirTransition", "8. AirMov",
            "9. getTickrate", "10. DirectCCIP", "11. GetRockets", "12. Rocket"
        ]

        # Re-match & Vehicle Change Tracking
        self._last_spawned_unit_ptr = 0
        self._last_spawned_unit_name = ""
        self._last_cgame_ptr = 0
        self._prompted_unknown_unit = ""

        # UI Setup
        self._init_ui()

        # Auto refresh timer for Game Connection & Status (1 Hz)
        self.status_timer = QTimer(self)
        self.status_timer.timeout.connect(self._on_status_tick)
        self.status_timer.start(1000)

        # Run initial preflight check on step 0
        self._load_step(0)

    def _init_ui(self):
        central_widget = QWidget(self)
        self.setCentralWidget(central_widget)
        main_layout = QVBoxLayout(central_widget)
        main_layout.setContentsMargins(16, 12, 16, 12)
        main_layout.setSpacing(10)

        # ===================================================
        # 1. Top Bar: App Title & Mode Switcher
        # ===================================================
        top_layout = QHBoxLayout()

        title_lbl = QLabel("🛠️ OFFSET REPAIR TOOL", self)
        title_lbl.setObjectName("header_title")
        title_lbl.setStyleSheet("font-size: 18px; font-weight: bold; color: #61AFEF;")
        top_layout.addWidget(title_lbl)

        top_layout.addStretch()

        self.btn_view_offsets = QPushButton("📋 View Offsets (HEX)", self)
        self.btn_view_offsets.setStyleSheet("background-color: #2D3748; color: #61AFEF; font-weight: bold; padding: 6px 12px;")
        self.btn_view_offsets.clicked.connect(self._show_offsets_hex_dialog)
        top_layout.addWidget(self.btn_view_offsets)

        self.btn_mode_repair = QPushButton("🔧 Repair Mode (ค้นหา Offset)", self)
        self.btn_mode_repair.setCheckable(True)
        self.btn_mode_repair.setChecked(True)
        self.btn_mode_repair.clicked.connect(lambda: self._switch_mode("repair"))
        top_layout.addWidget(self.btn_mode_repair)

        self.btn_mode_snapshot = QPushButton("📸 Snapshot Mode (จัดการตัวอย่าง)", self)
        self.btn_mode_snapshot.setCheckable(True)
        self.btn_mode_snapshot.clicked.connect(lambda: self._switch_mode("snapshot"))
        top_layout.addWidget(self.btn_mode_snapshot)

        main_layout.addLayout(top_layout)

        # ===================================================
        # 2. Step Progress Bar / Navigation Bar (1 to 9)
        # ===================================================
        self.navbar_layout = QHBoxLayout()
        self.navbar_layout.setSpacing(6)
        self.step_buttons = []

        for i, sname in enumerate(self.step_short_names):
            btn = QPushButton(sname, self)
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(lambda checked, idx=i: self._on_nav_clicked(idx))
            self.navbar_layout.addWidget(btn)
            self.step_buttons.append(btn)

        main_layout.addLayout(self.navbar_layout)

        # Divider
        line = QFrame()
        line.setFrameShape(QFrame.HLine)
        line.setFrameShadow(QFrame.Sunken)
        line.setStyleSheet("color: #2D313B;")
        main_layout.addWidget(line)

        # ===================================================
        # 3. Central Stacked Content: Repair Mode vs Snapshot Mode
        # ===================================================
        self.stacked_widget = QStackedWidget(self)

        # 3.1 Repair View
        self.repair_widget = QWidget(self)
        repair_layout = QVBoxLayout(self.repair_widget)
        repair_layout.setContentsMargins(0, 0, 0, 0)
        repair_layout.setSpacing(8)

        # -------------------------------------------------------------
        # 🔗 Unit Binding Control Bar (Bind Snap to Specific Unit)
        # -------------------------------------------------------------
        self.unit_bind_widget = QWidget(self)
        self.unit_bind_widget.setStyleSheet(
            "background-color: #21252B; border: 1px solid #3E4451; border-radius: 6px; padding: 4px;"
        )
        bind_bar_layout = QHBoxLayout(self.unit_bind_widget)
        bind_bar_layout.setContentsMargins(10, 4, 10, 4)
        bind_bar_layout.setSpacing(10)

        lbl_bind_icon = QLabel("🔗 ยูนิตที่ผูกไว้ (Binded Unit):", self)
        lbl_bind_icon.setStyleSheet("font-size: 12px; font-weight: bold; color: #61AFEF;")
        bind_bar_layout.addWidget(lbl_bind_icon)

        self.cmb_binded_unit = QComboBox(self)
        self.cmb_binded_unit.setStyleSheet(
            "background-color: #282C34; color: #FFFFFF; font-weight: bold; font-size: 12px; "
            "padding: 4px 10px; border: 1px solid #4B5263; border-radius: 4px; min-width: 130px;"
        )
        self.cmb_binded_unit.activated.connect(self._on_binded_unit_combo_changed)
        bind_bar_layout.addWidget(self.cmb_binded_unit)

        self.lbl_bind_status = QLabel("", self)
        self.lbl_bind_status.setStyleSheet("font-size: 11px; font-weight: bold;")
        self.lbl_bind_status.setWordWrap(True)
        bind_bar_layout.addWidget(self.lbl_bind_status, 1)

        self.btn_bind_current = QPushButton("🔗 ผูกกับยูนิตในเกมปัจจุบัน", self)
        self.btn_bind_current.setCursor(Qt.PointingHandCursor)
        self.btn_bind_current.setStyleSheet(
            "background-color: #2E7D32; color: white; font-weight: bold; padding: 5px 14px; "
            "border-radius: 4px; font-size: 11px;"
        )
        self.btn_bind_current.setToolTip("ตั้งค่ายูนิตที่กำลังขับในเกมขณะนี้ให้เป็นยูนิตที่ผูกไว้กับ Snapshot เพื่อใช้ Verify")
        self.btn_bind_current.clicked.connect(self._on_bind_current_unit_clicked)
        bind_bar_layout.addWidget(self.btn_bind_current)

        repair_layout.addWidget(self.unit_bind_widget)

        # Step Header & Instruction Box
        self.lbl_step_header = QLabel("", self)
        self.lbl_step_header.setStyleSheet("font-size: 15px; font-weight: bold; color: #FFFFFF;")
        repair_layout.addWidget(self.lbl_step_header)

        self.lbl_step_desc = QLabel("", self)
        self.lbl_step_desc.setStyleSheet("color: #9BA1A6; font-size: 12px;")
        self.lbl_step_desc.setWordWrap(True)
        repair_layout.addWidget(self.lbl_step_desc)

        self.lbl_preflight_banner = QLabel("", self)
        self.lbl_preflight_banner.setObjectName("status_banner")
        self.lbl_preflight_banner.setWordWrap(True)
        repair_layout.addWidget(self.lbl_preflight_banner)

        # Custom Step Action Container (เช่น ปุ่มเปิด Overlay)
        self.custom_action_container = QWidget(self)
        self.custom_action_layout = QHBoxLayout(self.custom_action_container)
        self.custom_action_layout.setContentsMargins(0, 0, 0, 0)
        repair_layout.addWidget(self.custom_action_container)

        # Split Compare Widget
        self.split_widget = SplitCompareWidget(self)
        self.split_widget.candidateChanged.connect(self._on_candidate_changed)
        self.split_widget.addSnapRequested.connect(self._on_quick_add_snap_clicked)
        repair_layout.addWidget(self.split_widget, 1)

        self.stacked_widget.addWidget(self.repair_widget)

        # 3.2 Snapshot Mode View
        self.snapshot_view_widget = QWidget(self)
        snap_layout = QVBoxLayout(self.snapshot_view_widget)
        snap_layout.setContentsMargins(0, 0, 0, 0)

        snap_top_btn_layout = QHBoxLayout()
        snap_title = QLabel("📸 Snapshot Manager (ตัวอย่างข้อมูลอ้างอิงสำหรับ Compare)", self)
        snap_title.setStyleSheet("font-size: 15px; font-weight: bold; color: #61AFEF;")
        snap_top_btn_layout.addWidget(snap_title)
        snap_top_btn_layout.addStretch()

        self.btn_snap_capture = QPushButton("📸 บันทึกตัวอย่างปัจจุบัน (getDataSample)", self)
        self.btn_snap_capture.setStyleSheet("background-color: #2E7D32; color: white;")
        self.btn_snap_capture.clicked.connect(self._on_capture_snapshot)
        snap_top_btn_layout.addWidget(self.btn_snap_capture)

        self.btn_snap_delete = QPushButton("🗑️ ลบตัวอย่าง (RemoveDataSample)", self)
        self.btn_snap_delete.setStyleSheet("background-color: #C62828; color: white;")
        self.btn_snap_delete.clicked.connect(self._on_delete_snapshot)
        snap_top_btn_layout.addWidget(self.btn_snap_delete)

        self.btn_snap_clear_all = QPushButton("🧹 ล้างข้อมูลทั้งหมด (Clear All)", self)
        self.btn_snap_clear_all.setStyleSheet("background-color: #7B1FA2; color: white; font-weight: bold;")
        self.btn_snap_clear_all.clicked.connect(self._on_clear_all_snapshots)
        snap_top_btn_layout.addWidget(self.btn_snap_clear_all)

        snap_layout.addLayout(snap_top_btn_layout)

        # Snapshots Table
        self.table_snapshots = QTableWidget(0, 5, self)
        self.table_snapshots.setHorizontalHeaderLabels(["ID", "Snapshot Name", "Vehicle Name", "Vehicle Type", "Created At"])
        self.table_snapshots.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table_snapshots.setSelectionBehavior(QTableWidget.SelectRows)
        snap_layout.addWidget(self.table_snapshots)

        self.stacked_widget.addWidget(self.snapshot_view_widget)

        main_layout.addWidget(self.stacked_widget, 1)

        # ===================================================
        # 4. Bottom Action Bar (Back, Rescan, Confirm & Next, Save)
        # ===================================================
        bottom_layout = QHBoxLayout()

        self.btn_back = QPushButton("⬅️ ย้อนกลับ (Back)", self)
        self.btn_back.clicked.connect(self._on_back_clicked)
        bottom_layout.addWidget(self.btn_back)

        self.btn_rescan = QPushButton("🔄 เริ่มสแกนใหม่ (Rescan)", self)
        self.btn_rescan.setObjectName("btn_scan")
        self.btn_rescan.clicked.connect(self._on_rescan_clicked)
        bottom_layout.addWidget(self.btn_rescan)

        self.btn_quick_add_snap = QPushButton("➕ Add Snap (บันทึกตัวอย่าง)", self)
        self.btn_quick_add_snap.setCursor(Qt.PointingHandCursor)
        self.btn_quick_add_snap.setStyleSheet("background-color: #E65100; color: white; font-weight: bold; padding: 6px 14px; border-radius: 4px;")
        self.btn_quick_add_snap.setToolTip("บันทึกหรืออัปเดต Snapshot ตัวอย่างสำหรับขั้นตอนนี้")
        self.btn_quick_add_snap.clicked.connect(self._on_quick_add_snap_clicked)
        bottom_layout.addWidget(self.btn_quick_add_snap)

        bottom_layout.addStretch()

        self.btn_export_all = QPushButton("💾 บันทึก Offset ทั้งหมด (Save All)", self)
        self.btn_export_all.setStyleSheet("background-color: #455A64; color: white;")
        self.btn_export_all.clicked.connect(self._on_save_all_clicked)
        bottom_layout.addWidget(self.btn_export_all)

        self.btn_next = QPushButton("✅ ยืนยัน & ไปต่อ (Confirm & Next) ➡️", self)
        self.btn_next.setObjectName("btn_next")
        self.btn_next.clicked.connect(self._on_next_clicked)
        bottom_layout.addWidget(self.btn_next)

        main_layout.addLayout(bottom_layout)

        # Status Bar
        self.statusBar = QStatusBar(self)
        self.setStatusBar(self.statusBar)
        self.lbl_game_status = QLabel("กำลังตรวจจับเกม 'aces'...", self)
        self.statusBar.addWidget(self.lbl_game_status)

    def _switch_mode(self, mode):
        self.current_mode = mode
        if mode == "repair":
            self.btn_mode_repair.setChecked(True)
            self.btn_mode_snapshot.setChecked(False)
            self.stacked_widget.setCurrentWidget(self.repair_widget)
            self._load_step(self.current_step_idx)
        else:
            self.btn_mode_repair.setChecked(False)
            self.btn_mode_snapshot.setChecked(True)
            self.stacked_widget.setCurrentWidget(self.snapshot_view_widget)
            self._refresh_snapshots_table()

    def _update_navbar_appearance(self):
        """
        อัปเดต Visual Appearance ของปุ่ม Step Navigation Bar (1 ถึง 9):
        - Success: ไอคอน ✅ พื้นหลังเขียว ขอบเขียว
        - Current: ไอคอน 👉 ขอบฟ้าหนา 2px หรือขอบเขียว/แดงตามสถานะ
        - Unsuccess: ไอคอน ❌ พื้นหลังแดง ขอบแดง
        - Locked: ไอคอน 🔒 ขอบประสีเทาจาง (ห้ามข้าม)
        """
        for i, btn in enumerate(self.step_buttons):
            sname = self.step_short_names[i]
            is_current = (i == self.current_step_idx)
            is_done = self.step_completed[i]
            is_fail = self.step_failed[i]
            is_unlocked = (i <= self.max_unlocked_step)

            # กำหนดข้อความและไอคอน
            if is_current:
                if is_fail:
                    btn.setText(f"👉 ❌ {sname}")
                elif is_done:
                    btn.setText(f"👉 ✅ {sname}")
                else:
                    btn.setText(f"👉 🔵 {sname}")
            elif is_done:
                btn.setText(f"✅ {sname}")
            elif is_fail:
                btn.setText(f"❌ {sname}")
            elif is_unlocked:
                btn.setText(f"⚪ {sname}")
            else:
                btn.setText(f"🔒 {sname}")

            # กำหนดสไตล์ Appearance แยกตามสถานะ
            if is_current:
                if is_fail:
                    style = (
                        "QPushButton {"
                        " background-color: #381E22; color: #FF8B94; border: 2px solid #E06C75;"
                        " border-radius: 6px; padding: 6px 10px; font-weight: bold; font-size: 12px;"
                        "}"
                        "QPushButton:hover { background-color: #4A262B; border-color: #FF8B94; }"
                    )
                elif is_done:
                    style = (
                        "QPushButton {"
                        " background-color: #1A3528; color: #A3E635; border: 2px solid #4CAF50;"
                        " border-radius: 6px; padding: 6px 10px; font-weight: bold; font-size: 12px;"
                        "}"
                        "QPushButton:hover { background-color: #244C3A; border-color: #81C784; }"
                    )
                else:
                    style = (
                        "QPushButton {"
                        " background-color: #1D3354; color: #FFFFFF; border: 2px solid #61AFEF;"
                        " border-radius: 6px; padding: 6px 10px; font-weight: bold; font-size: 12px;"
                        "}"
                        "QPushButton:hover { background-color: #25426E; border-color: #90CAF9; }"
                    )
            elif is_done:
                style = (
                    "QPushButton {"
                    " background-color: #172D1E; color: #98C379; border: 1px solid #2E7D32;"
                    " border-radius: 6px; padding: 6px 10px; font-weight: bold; font-size: 12px;"
                    "}"
                    "QPushButton:hover { background-color: #203E2A; border-color: #4CAF50; }"
                )
            elif is_fail:
                style = (
                    "QPushButton {"
                    " background-color: #2D1A1D; color: #E06C75; border: 1px solid #8B252C;"
                    " border-radius: 6px; padding: 6px 10px; font-weight: bold; font-size: 12px;"
                    "}"
                    "QPushButton:hover { background-color: #3D2227; border-color: #E06C75; }"
                )
            elif is_unlocked:
                style = (
                    "QPushButton {"
                    " background-color: #20242D; color: #ABB2BF; border: 1px solid #3E4452;"
                    " border-radius: 6px; padding: 6px 10px; font-weight: bold; font-size: 12px;"
                    "}"
                    "QPushButton:hover { background-color: #2B303C; border-color: #5C6370; }"
                )
            else:
                style = (
                    "QPushButton {"
                    " background-color: #14161B; color: #555A64; border: 1px dashed #282C34;"
                    " border-radius: 6px; padding: 6px 10px; font-weight: normal; font-size: 12px;"
                    "}"
                    "QPushButton:hover { background-color: #1A1C23; border-color: #3E4452; }"
                )

            btn.setStyleSheet(style)

    def _on_nav_clicked(self, step_idx):
        if not (0 <= step_idx < len(self.modules)):
            return

        # ป้องกันการข้ามขั้นตอน (Can't step skip)
        if step_idx > self.max_unlocked_step:
            curr_title = self.modules[self.current_step_idx].step_title
            target_title = self.modules[step_idx].step_title
            QMessageBox.warning(
                self,
                "🚫 ไม่สามารถข้ามขั้นตอนได้ (Can't Skip)",
                f"ขั้นตอนที่ {step_idx + 1} ({target_title}) ยังไม่ถูกปลดล็อก!\n\n"
                f"🔒 กรุณาดำเนินการขั้นตอนที่ {self.current_step_idx + 1} ({curr_title}) ให้สำเร็จและกดยืนยัน (Confirm & Next) ก่อน จึงจะสามารถไปต่อได้"
            )
            self._update_navbar_appearance()
            return

        self._load_step(step_idx)

    # ===================================================
    # Unit Binding Handlers
    # ===================================================
    def _refresh_unit_binding_ui(self, reload_step=False):
        binded_unit = self.snapshot_db.get_binded_unit()
        cur_unit = (self.game_ctx.current_unit_name or "").strip()

        # Update Dropdown items
        distinct_units = self.snapshot_db.list_distinct_units()
        if binded_unit and binded_unit not in distinct_units:
            distinct_units.insert(0, binded_unit)

        self.cmb_binded_unit.blockSignals(True)
        self.cmb_binded_unit.clear()
        if not distinct_units:
            self.cmb_binded_unit.addItem("ยังไม่มี Snapshot ในระบบ")
        else:
            for u in distinct_units:
                self.cmb_binded_unit.addItem(u)
            if binded_unit:
                idx = self.cmb_binded_unit.findText(binded_unit)
                if idx >= 0:
                    self.cmb_binded_unit.setCurrentIndex(idx)
        self.cmb_binded_unit.blockSignals(False)

        # Check Match
        is_matched = is_unit_matched(cur_unit, binded_unit) if binded_unit else True

        if not binded_unit:
            self.lbl_bind_status.setText("⚠️ ยังไม่ได้ผูกยูนิตถาวร (กดปุ่มเพื่อผูกกับยูนิตปัจจุบัน)")
            self.lbl_bind_status.setStyleSheet("color: #E5C07B; font-weight: bold; font-size: 11px;")
        elif is_matched:
            self.lbl_bind_status.setText(f"🟢 [ผูกตรงกัน: {binded_unit}] ยูนิตในเกมตรงกับ Snapshot — พร้อมสำหรับการ Verify New Offset")
            self.lbl_bind_status.setStyleSheet("color: #98C379; font-weight: bold; font-size: 11px;")
        else:
            self.lbl_bind_status.setText(f"⛔ [ยูนิตไม่ตรงกัน] ในเกม='{cur_unit}' | ผูกไว้='{binded_unit}' (ล็อคการ Verify! ต้องใช้ '{binded_unit}' เท่านั้น)")
            self.lbl_bind_status.setStyleSheet("color: #E06C75; font-weight: bold; font-size: 11px;")

        if reload_step:
            self._load_step(self.current_step_idx)

    def _on_binded_unit_combo_changed(self, idx):
        selected_unit = self.cmb_binded_unit.currentText()
        if selected_unit and selected_unit != "ยังไม่มี Snapshot ในระบบ":
            self.snapshot_db.set_binded_unit(selected_unit)
            self._refresh_unit_binding_ui(reload_step=True)

    def _on_bind_current_unit_clicked(self):
        self.game_ctx.refresh(force=True)
        cur_unit = self.game_ctx.current_unit_name
        if not self.game_ctx.is_connected or not cur_unit or cur_unit in ("Unknown", "None (In Hangar / Not Spawned)"):
            QMessageBox.warning(self, "คำเตือน", "กรุณาเปิดเกมและเกิดตัวในโหมด Test Drive ก่อนกดผูกยูนิต")
            return

        self.snapshot_db.set_binded_unit(cur_unit)
        binded_snap = self.snapshot_db.get_binded_snapshot(cur_unit)
        if not binded_snap:
            ret = QMessageBox.question(
                self,
                "ผูกยูนิตสำเร็จ (ยังไม่มี Snapshot)",
                f"ตั้งค่ายูนิตที่ผูกไว้ (Binded Unit) เป็น '{cur_unit}' เรียบร้อยแล้ว!\n\n"
                f"ยูนิตนี้ยังไม่มีข้อมูล Snapshot ในระบบ ท่านต้องการบันทึก Snapshot สดตอนนี้เลยหรือไม่?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes
            )
            if ret == QMessageBox.Yes:
                self._on_capture_snapshot()
        else:
            QMessageBox.information(
                self,
                "ผูกยูนิตสำเร็จ",
                f"สลับมาผูกกับยูนิต '{cur_unit}' เรียบร้อยแล้ว!\n"
                f"พบ Snapshot อ้างอิง: '{binded_snap['name']}' พร้อมสำหรับการ Verify New Offset"
            )

        self._refresh_unit_binding_ui(reload_step=True)

    def _load_step(self, step_idx):
        self.current_step_idx = step_idx
        mod = self.modules[step_idx]

        # Check Preflight Guard & Unit Binding
        self.game_ctx.refresh()
        self.shared_state["snapshot_db"] = self.snapshot_db
        self.shared_state["cgame_ptr"] = self.game_ctx.cgame_ptr
        self.shared_state["my_unit_ptr"] = self.game_ctx.my_unit_ptr
        self.shared_state["my_unit_name"] = self.game_ctx.current_unit_name
        self.shared_state["my_unit_type"] = self.game_ctx.current_unit_type
        self._refresh_unit_binding_ui(reload_step=False)
        ok, msg = mod.check_preflight(self.game_ctx, self.snapshot_db)

        # Sync verification state for Step 1
        if step_idx == 0 and getattr(mod, "is_verified", False):
            self.step_completed[0] = True
            self.step_failed[0] = False
            self.max_unlocked_step = max(self.max_unlocked_step, 1)

        # Update Failure / Success tracking
        if not ok and not self.step_completed[step_idx]:
            self.step_failed[step_idx] = True
        elif ok and not self.step_completed[step_idx]:
            self.step_failed[step_idx] = False

        # Header Info with Status Badge
        if self.step_completed[step_idx]:
            status_badge = "<span style='color:#98C379; font-size:13px; font-weight:bold;'>[✅ สำเร็จแล้ว - Complete]</span>"
        elif self.step_failed[step_idx]:
            status_badge = "<span style='color:#E06C75; font-size:13px; font-weight:bold;'>[⚠️ ยังไม่ผ่าน - Unsuccess]</span>"
        else:
            status_badge = "<span style='color:#61AFEF; font-size:13px; font-weight:bold;'>[👉 กำลังดำเนินการ - In Progress]</span>"

        self.lbl_step_header.setText(f"{mod.step_title}  {status_badge}")
        self.lbl_step_desc.setText(f"{mod.step_desc}\n{mod.preflight_instructions}")

        if ok:
            self.lbl_preflight_banner.setText(f"✅ สถานะพร้อม: {msg}")
            self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            self.btn_rescan.setEnabled(True)
            self.btn_next.setEnabled(True)
        else:
            self.lbl_preflight_banner.setText(f"⚠️ เงื่อนไขยังไม่พร้อม: {msg}")
            self.lbl_preflight_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828;")
            self.btn_rescan.setEnabled(False)
            self.btn_next.setEnabled(False)

        # Back button state (Always allows going back to completed steps)
        self.btn_back.setEnabled(step_idx > 0)

        # Update navbar buttons appearance
        self._update_navbar_appearance()

        # Setup custom widget
        for i in reversed(range(self.custom_action_layout.count())):
            w = self.custom_action_layout.itemAt(i).widget()
            if w:
                w.setParent(None)

        custom_w = mod.build_custom_widget(self.custom_action_container, controller=self)
        if custom_w:
            self.custom_action_layout.addWidget(custom_w)

        # Rework transition step: Hide split_widget so no stale GroundMove tables are visible
        is_transition = (getattr(mod, "step_id", "") == "air_unit_transition")
        # Configure table headers and analysis mode for custom modules (e.g. Step 9)
        if hasattr(self.split_widget, "set_diff_header_labels"):
            custom_headers = getattr(mod, "custom_table_headers", None)
            self.split_widget.set_diff_header_labels(custom_headers)
            self.split_widget.set_analysis_mode(getattr(mod, "is_analysis_mode", False))

        self.split_widget.setVisible(not is_transition)
        if is_transition:
            self.split_widget.set_candidates([])
            self.split_widget.set_comparison_data([])
        else:
            if mod.candidates:
                self.split_widget.set_candidates(mod.candidates)
                self.split_widget.set_comparison_data(mod.comparison_data)
            elif ok:
                # Auto scan once if ready
                self._run_scan_for_current_step()
            else:
                self.split_widget.set_candidates([])
                self.split_widget.set_comparison_data([])

    def _run_scan_for_current_step(self):
        mod = self.modules[self.current_step_idx]
        candidates = mod.scan(self.game_ctx, self.snapshot_db, self.shared_state)
        self.split_widget.set_candidates(candidates)

        selected = self.split_widget.get_selected_candidate()
        mod.selected_candidate = selected
        diffs = mod.compare(self.game_ctx, self.snapshot_db, selected, self.shared_state)
        self.split_widget.set_comparison_data(diffs)

        # -------------------------------------------------------------
        # 🔗 Unit Binding Strict Enforcement (Can only verify binded unit)
        # -------------------------------------------------------------
        binded_unit = self.snapshot_db.get_binded_unit()
        cur_unit = (self.game_ctx.current_unit_name or "").strip()
        is_unit_ok = (not binded_unit) or is_unit_matched(cur_unit, binded_unit)

        if not is_unit_ok:
            self.btn_next.setEnabled(False)
            self.step_failed[self.current_step_idx] = True
            self.lbl_preflight_banner.setText(
                f"⛔ ล็อคการ Verify: ยูนิตในเกมขณะนี้ ('{cur_unit}') ไม่ตรงกับยูนิตที่ผูกไว้กับ Snapshot ('{binded_unit}')\n"
                f"• ค่า View, Ballistics และ AllUnit ใน Test Drive จะเปลี่ยนไปตามยูนิตเฉพาะ\n"
                f"• ต้องใช้ยูนิตที่ผูกไว้ ('{binded_unit}') เท่านั้นในการ Verify New Offset (กรุณาเปลี่ยนไปขับ '{binded_unit}' หรือกด [🔗 ผูกกับยูนิตในเกมปัจจุบัน])"
            )
            self.lbl_preflight_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828;")
            self._update_navbar_appearance()
            return

        # ปรับสถานะปุ่ม Next, Banner, และ Step Tracking สำหรับแต่ละ Step
        if self.current_step_idx == 0:
            if getattr(mod, "is_verified", False):
                self.btn_next.setEnabled(True)
                self.step_completed[0] = True
                self.step_failed[0] = False
                self.max_unlocked_step = max(self.max_unlocked_step, 1)
                self.lbl_preflight_banner.setText(getattr(mod, "verified_message", "✅ ยืนยันสำเร็จ"))
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            else:
                self.btn_next.setEnabled(False)
                self.step_failed[0] = True
                self.lbl_preflight_banner.setText(getattr(mod, "verified_message", "⚠️ ยังไม่พบ Snapshot"))
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D3523; color: #E5C07B; border: 1px solid #C68228;")
        elif self.current_step_idx == 1:
            cnt = self.shared_state.get("live_units_count", 0)
            if cnt > 0:
                self.btn_next.setEnabled(True)
                self.step_failed[1] = False
                self.lbl_preflight_banner.setText(f"✅ พบยูนิตใน Memory ทั้งหมด {cnt} ยูนิต (พร้อมไปยังขั้นตอนถัดไป)")
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            else:
                self.btn_next.setEnabled(False)
                self.step_failed[1] = True
                self.lbl_preflight_banner.setText("⚠️ ยังไม่พบยูนิตใน Memory (จำนวนยูนิตเป็น 0)")
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828;")
        elif self.current_step_idx == 2:
            is_valid, reason = mod.verify(self.game_ctx, selected, self.shared_state)
            if is_valid:
                self.btn_next.setEnabled(True)
                self.step_failed[2] = False
                cam_ptr = self.shared_state.get('cam_ptr', 0)
                mat_off = self.shared_state.get('view_matrix_off', mul.OFF_VIEW_MATRIX)
                self.lbl_preflight_banner.setText(f"✅ ยืนยัน View Matrix สำเร็จ: Camera={hex(cam_ptr)}, Matrix={hex(mat_off)} (พร้อมไปยังขั้นตอนถัดไป)")
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            else:
                self.btn_next.setEnabled(False)
                self.step_failed[2] = True
                self.lbl_preflight_banner.setText(f"⚠️ ตรวจสอบ View Matrix ไม่ผ่าน: {reason}")
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828;")
        elif self.current_step_idx == 3:
            is_valid, reason = mod.verify(self.game_ctx, selected, self.shared_state)
            if is_valid:
                self.btn_next.setEnabled(True)
                self.step_failed[3] = False
                bmin = selected.get("bbmin_off", mul.OFF_UNIT_BBMIN) if selected else mul.OFF_UNIT_BBMIN
                bmax = selected.get("bbmax_off", mul.OFF_UNIT_BBMAX) if selected else mul.OFF_UNIT_BBMAX
                self.lbl_preflight_banner.setText(f"✅ ยืนยัน BBox สำเร็จ: Min={hex(bmin)}, Max={hex(bmax)} (เปรียบเทียบยูนิตตรงตาม Snapshot) [พร้อมไปยังขั้นตอนถัดไป]")
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            else:
                self.btn_next.setEnabled(False)
                self.step_failed[3] = True
                self.lbl_preflight_banner.setText(f"⚠️ ตรวจสอบ BBox ไม่ผ่าน: {reason}")
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828;")
        elif self.current_step_idx == 4:
            is_valid, reason = mod.verify(self.game_ctx, selected, self.shared_state)
            if is_valid:
                self.btn_next.setEnabled(True)
                self.step_completed[4] = True
                self.step_failed[4] = False
                self.max_unlocked_step = max(self.max_unlocked_step, 5)
                self.lbl_preflight_banner.setText(f"✅ ยืนยัน Ballistics สำเร็จ: {reason} [พร้อมไปยังขั้นตอนถัดไป]")
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            else:
                self.btn_next.setEnabled(False)
                self.step_failed[4] = True
                self.lbl_preflight_banner.setText(f"⚠️ ตรวจสอบ Ballistics ไม่ผ่าน: {reason}")
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828;")
        elif self.current_step_idx == 5:
            is_valid, reason = mod.verify(self.game_ctx, selected, self.shared_state)
            if is_valid:
                self.btn_next.setEnabled(True)
                self.step_completed[5] = True
                self.step_failed[5] = False
                self.max_unlocked_step = max(self.max_unlocked_step, 6)
                self.lbl_preflight_banner.setText(f"✅ ยืนยัน Ground Movements สำเร็จ: {reason} [พร้อมไปยังขั้นตอนถัดไป]")
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            else:
                self.btn_next.setEnabled(False)
                self.step_failed[5] = True
                self.lbl_preflight_banner.setText(f"⚠️ ตรวจสอบ Ground Movements ไม่ผ่าน: {reason}")
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828;")
        elif self.current_step_idx == 6:
            if getattr(mod, "is_verified", False):
                self.btn_next.setEnabled(True)
                self.step_completed[6] = True
                self.step_failed[6] = False
                self.max_unlocked_step = max(self.max_unlocked_step, 7)
                self.lbl_preflight_banner.setText(getattr(mod, "verified_message", "✅ บันทึก Air Snapshot และผูกเครื่องบินสำเร็จ"))
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            else:
                self.btn_next.setEnabled(False)
                self.step_failed[6] = True
                self.lbl_preflight_banner.setText("⚠️ กรุณากดปุ่ม [➕ บันทึก Air Snapshot & ผูกยูนิต] ด้านล่าง เพื่อยืนยันและไปต่อ")
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D3523; color: #E5C07B; border: 1px solid #C68228;")
        elif self.current_step_idx == 7:
            is_valid, reason = mod.verify(self.game_ctx, selected, self.shared_state)
            if is_valid:
                self.btn_next.setEnabled(True)
                self.step_completed[7] = True
                self.step_failed[7] = False
                self.max_unlocked_step = max(self.max_unlocked_step, 8)
                self.lbl_preflight_banner.setText(f"✅ {reason} [พร้อมไปยังขั้นตอนถัดไป]")
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            else:
                self.btn_next.setEnabled(False)
                self.step_failed[7] = True
                self.lbl_preflight_banner.setText(f"⚠️ ตรวจสอบ Air Movements ไม่ผ่าน: {reason}")
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828;")
        elif self.current_step_idx == 8:
            is_valid, reason = mod.verify(self.game_ctx, selected, self.shared_state)
            if is_valid:
                self.btn_next.setEnabled(True)
                self.step_completed[8] = True
                self.step_failed[8] = False
                self.max_unlocked_step = max(self.max_unlocked_step, 9)
                self.lbl_preflight_banner.setText(f"✅ {reason} [พร้อมไปยังขั้นตอนถัดไป]")
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            else:
                self.btn_next.setEnabled(False)
                self.step_failed[8] = True
                self.lbl_preflight_banner.setText(f"⚠️ ตรวจสอบ Tickrate ยังไม่ครบ 5 ช่วง: {reason}")
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828;")
        elif self.current_step_idx == 9:
            is_valid, reason = mod.verify(self.game_ctx, selected, self.shared_state)
            if is_valid:
                self.btn_next.setEnabled(True)
                self.step_completed[9] = True
                self.step_failed[9] = False
                self.max_unlocked_step = max(self.max_unlocked_step, 10)
                self.lbl_preflight_banner.setText(f"✅ {reason} [พร้อมไปยังขั้นตอนถัดไป]")
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            else:
                self.btn_next.setEnabled(False)
                self.step_failed[9] = True
                self.lbl_preflight_banner.setText(f"⚠️ ตรวจสอบ DirectCCIP ไม่ผ่าน: {reason}")
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828;")
        else:
            is_valid, reason = mod.verify(self.game_ctx, selected, self.shared_state)
            if is_valid:
                self.btn_next.setEnabled(True)
                self.step_failed[self.current_step_idx] = False
                self.lbl_preflight_banner.setText(f"✅ ตรวจสอบผ่านเกณฑ์: {reason}")
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            else:
                self.btn_next.setEnabled(False)
                self.step_failed[self.current_step_idx] = True
                self.lbl_preflight_banner.setText(f"⚠️ ไม่ผ่านเกณฑ์: {reason}")
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828;")

        self._update_navbar_appearance()

    def _on_candidate_changed(self, candidate):
        mod = self.modules[self.current_step_idx]
        mod.selected_candidate = candidate
        diffs = mod.compare(self.game_ctx, self.snapshot_db, candidate, self.shared_state)
        self.split_widget.set_comparison_data(diffs)

        # -------------------------------------------------------------
        # 🔗 Unit Binding Strict Enforcement (Can only verify binded unit)
        # -------------------------------------------------------------
        binded_unit = self.snapshot_db.get_binded_unit()
        cur_unit = (self.game_ctx.current_unit_name or "").strip()
        is_unit_ok = (not binded_unit) or is_unit_matched(cur_unit, binded_unit)

        if not is_unit_ok:
            self.btn_next.setEnabled(False)
            self.step_failed[self.current_step_idx] = True
            self.lbl_preflight_banner.setText(
                f"⛔ ล็อคการ Verify: ยูนิตในเกมขณะนี้ ('{cur_unit}') ไม่ตรงกับยูนิตที่ผูกไว้กับ Snapshot ('{binded_unit}')\n"
                f"• ค่า View, Ballistics และ AllUnit ใน Test Drive จะเปลี่ยนไปตามยูนิตเฉพาะ\n"
                f"• ต้องใช้ยูนิตที่ผูกไว้ ('{binded_unit}') เท่านั้นในการ Verify New Offset (กรุณาเปลี่ยนไปขับ '{binded_unit}' หรือกด [🔗 ผูกกับยูนิตในเกมปัจจุบัน])"
            )
            self.lbl_preflight_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828;")
            self._update_navbar_appearance()
            return

        if self.current_step_idx == 0:
            if getattr(mod, "is_verified", False):
                self.btn_next.setEnabled(True)
                self.step_completed[0] = True
                self.step_failed[0] = False
                self.max_unlocked_step = max(self.max_unlocked_step, 1)
                self.lbl_preflight_banner.setText(getattr(mod, "verified_message", "✅ ยืนยันสำเร็จ"))
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            else:
                self.btn_next.setEnabled(False)
                self.step_failed[0] = True
                self.lbl_preflight_banner.setText(getattr(mod, "verified_message", "⚠️ ยังไม่พบ Snapshot"))
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D3523; color: #E5C07B; border: 1px solid #C68228;")
        elif self.current_step_idx == 1:
            cnt = self.shared_state.get("live_units_count", 0)
            if cnt > 0:
                self.btn_next.setEnabled(True)
                self.step_failed[1] = False
                self.lbl_preflight_banner.setText(f"✅ พบยูนิตใน Memory ทั้งหมด {cnt} ยูนิต (พร้อมไปยังขั้นตอนถัดไป)")
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            else:
                self.btn_next.setEnabled(False)
                self.step_failed[1] = True
                self.lbl_preflight_banner.setText("⚠️ ยังไม่พบยูนิตใน Memory (จำนวนยูนิตเป็น 0)")
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828;")
        elif self.current_step_idx == 2:
            is_valid, reason = mod.verify(self.game_ctx, candidate, self.shared_state)
            if is_valid:
                self.btn_next.setEnabled(True)
                self.step_failed[2] = False
                cam_ptr = self.shared_state.get('cam_ptr', 0)
                mat_off = self.shared_state.get('view_matrix_off', mul.OFF_VIEW_MATRIX)
                self.lbl_preflight_banner.setText(f"✅ ยืนยัน View Matrix สำเร็จ: Camera={hex(cam_ptr)}, Matrix={hex(mat_off)} (พร้อมไปยังขั้นตอนถัดไป)")
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            else:
                self.btn_next.setEnabled(False)
                self.step_failed[2] = True
                self.lbl_preflight_banner.setText(f"⚠️ ตรวจสอบ View Matrix ไม่ผ่าน: {reason}")
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828;")
        elif self.current_step_idx == 3:
            is_valid, reason = mod.verify(self.game_ctx, candidate, self.shared_state)
            if is_valid:
                self.btn_next.setEnabled(True)
                self.step_failed[3] = False
                bmin = candidate.get("bbmin_off", mul.OFF_UNIT_BBMIN) if candidate else mul.OFF_UNIT_BBMIN
                bmax = candidate.get("bbmax_off", mul.OFF_UNIT_BBMAX) if candidate else mul.OFF_UNIT_BBMAX
                self.lbl_preflight_banner.setText(f"✅ ยืนยัน BBox สำเร็จ: Min={hex(bmin)}, Max={hex(bmax)} (เปรียบเทียบยูนิตตรงตาม Snapshot) [พร้อมไปยังขั้นตอนถัดไป]")
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            else:
                self.btn_next.setEnabled(False)
                self.step_failed[3] = True
                self.lbl_preflight_banner.setText(f"⚠️ ตรวจสอบ BBox ไม่ผ่าน: {reason}")
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828;")
        elif self.current_step_idx == 4:
            is_valid, reason = mod.verify(self.game_ctx, candidate, self.shared_state)
            if is_valid:
                self.btn_next.setEnabled(True)
                self.step_completed[4] = True
                self.step_failed[4] = False
                self.max_unlocked_step = max(self.max_unlocked_step, 5)
                self.lbl_preflight_banner.setText(f"✅ ยืนยัน Ballistics สำเร็จ: {reason} [พร้อมไปยังขั้นตอนถัดไป]")
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            else:
                self.btn_next.setEnabled(False)
                self.step_failed[4] = True
                self.lbl_preflight_banner.setText(f"⚠️ ตรวจสอบ Ballistics ไม่ผ่าน: {reason}")
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828;")
        elif self.current_step_idx == 5:
            is_valid, reason = mod.verify(self.game_ctx, candidate, self.shared_state)
            if is_valid:
                self.btn_next.setEnabled(True)
                self.step_completed[5] = True
                self.step_failed[5] = False
                self.max_unlocked_step = max(self.max_unlocked_step, 6)
                self.lbl_preflight_banner.setText(f"✅ ยืนยัน Ground Movements สำเร็จ: {reason} [พร้อมไปยังขั้นตอนถัดไป]")
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            else:
                self.btn_next.setEnabled(False)
                self.step_failed[5] = True
                self.lbl_preflight_banner.setText(f"⚠️ ตรวจสอบ Ground Movements ไม่ผ่าน: {reason}")
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828;")
        elif self.current_step_idx == 6:
            if getattr(mod, "is_verified", False):
                self.btn_next.setEnabled(True)
                self.step_completed[6] = True
                self.step_failed[6] = False
                self.max_unlocked_step = max(self.max_unlocked_step, 7)
                self.lbl_preflight_banner.setText(getattr(mod, "verified_message", "✅ บันทึก Air Snapshot และผูกเครื่องบินสำเร็จ"))
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            else:
                self.btn_next.setEnabled(False)
                self.step_failed[6] = True
                self.lbl_preflight_banner.setText("⚠️ กรุณากดปุ่ม [➕ บันทึก Air Snapshot & ผูกยูนิต] ด้านล่าง เพื่อยืนยันและไปต่อ")
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D3523; color: #E5C07B; border: 1px solid #C68228;")
        elif self.current_step_idx == 7:
            is_valid, reason = mod.verify(self.game_ctx, candidate, self.shared_state)
            if is_valid:
                self.btn_next.setEnabled(True)
                self.step_completed[7] = True
                self.step_failed[7] = False
                self.max_unlocked_step = max(self.max_unlocked_step, 8)
                self.lbl_preflight_banner.setText(f"✅ {reason} [พร้อมไปยังขั้นตอนถัดไป]")
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            else:
                self.btn_next.setEnabled(False)
                self.step_failed[7] = True
                self.lbl_preflight_banner.setText(f"⚠️ ตรวจสอบ Air Movements ไม่ผ่าน: {reason}")
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828;")
        elif self.current_step_idx == 8:
            is_valid, reason = mod.verify(self.game_ctx, candidate, self.shared_state)
            if is_valid:
                self.btn_next.setEnabled(True)
                self.step_completed[8] = True
                self.step_failed[8] = False
                self.max_unlocked_step = max(self.max_unlocked_step, 9)
                self.lbl_preflight_banner.setText(f"✅ {reason} [พร้อมไปยังขั้นตอนถัดไป]")
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            else:
                self.btn_next.setEnabled(False)
                self.step_failed[8] = True
                self.lbl_preflight_banner.setText(f"⚠️ ตรวจสอบ Tickrate ยังไม่ครบ 5 ช่วง: {reason}")
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828;")
        elif self.current_step_idx == 9:
            is_valid, reason = mod.verify(self.game_ctx, candidate, self.shared_state)
            if is_valid:
                self.btn_next.setEnabled(True)
                self.step_completed[9] = True
                self.step_failed[9] = False
                self.max_unlocked_step = max(self.max_unlocked_step, 10)
                self.lbl_preflight_banner.setText(f"✅ {reason} [พร้อมไปยังขั้นตอนถัดไป]")
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            else:
                self.btn_next.setEnabled(False)
                self.step_failed[9] = True
                self.lbl_preflight_banner.setText(f"⚠️ ตรวจสอบ DirectCCIP ไม่ผ่าน: {reason}")
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828;")
        else:
            is_valid, reason = mod.verify(self.game_ctx, candidate, self.shared_state)
            if is_valid:
                self.btn_next.setEnabled(True)
                self.step_failed[self.current_step_idx] = False
                self.lbl_preflight_banner.setText(f"✅ ตรวจสอบผ่านเกณฑ์: {reason}")
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            else:
                self.btn_next.setEnabled(False)
                self.step_failed[self.current_step_idx] = True
                self.lbl_preflight_banner.setText(f"⚠️ ไม่ผ่านเกณฑ์: {reason}")
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828;")

        self._update_navbar_appearance()

    def _on_rescan_clicked(self):
        self.game_ctx.refresh(force=True)
        mod = self.modules[self.current_step_idx]
        mod.candidates = []
        mod.selected_candidate = None
        mod.comparison_data = []
        self._run_scan_for_current_step()

    def _on_quick_add_snap_clicked(self):
        mod = self.modules[self.current_step_idx]
        if hasattr(mod, "capture_snapshot_from_step"):
            mod.capture_snapshot_from_step(self)
        elif hasattr(mod, "capture_air_snapshot"):
            mod.capture_air_snapshot(self, self)
        else:
            self._on_capture_snapshot()

    def _on_back_clicked(self):
        if self.current_step_idx > 0:
            self._load_step(self.current_step_idx - 1)

    def _on_next_clicked(self):
        mod = self.modules[self.current_step_idx]
        selected = self.split_widget.get_selected_candidate()

        # -------------------------------------------------------------
        # 🔗 Unit Binding Strict Enforcement (Can only proceed with binded unit)
        # -------------------------------------------------------------
        binded_unit = self.snapshot_db.get_binded_unit()
        cur_unit = (self.game_ctx.current_unit_name or "").strip()
        if binded_unit and not is_unit_matched(cur_unit, binded_unit):
            self.btn_next.setEnabled(False)
            self.step_failed[self.current_step_idx] = True
            self._update_navbar_appearance()
            QMessageBox.critical(
                self,
                "⛔ ไม่อนุญาตให้ Verify ข้ามยูนิต (Unit Mismatch)",
                f"ยูนิตในเกมปัจจุบัน ('{cur_unit}') ไม่ตรงกับยูนิตที่ผูกไว้กับ Snapshot ('{binded_unit}')!\n\n"
                f"เหตุผลทางเทคนิค:\n"
                f"• View Matrix / FOV แตกต่างกันตามประเภทยูนิต\n"
                f"• AllUnit ใน Test Drive มีการจัดวางและชุดบอทต่างกันตามสัญชาติและ Battle Rating\n"
                f"• Ballistics (ความเร็วกระสุน, คาลิเบอร์, มวล, Drag) ผูกติดกับกระสุนและปืนของยูนิตเฉพาะ\n\n"
                f"วิธีแก้ไข:\n"
                f"1. สลับไปขับยูนิต '{binded_unit}' ในเกม War Thunder\n"
                f"2. หรือกดปุ่ม [🔗 ผูกกับยูนิตในเกมปัจจุบัน] ที่แถบด้านบน เพื่อเปลี่ยนไปใช้ยูนิต '{cur_unit}'"
            )
            return

        # Run verify
        is_valid, reason = mod.verify(self.game_ctx, selected, self.shared_state)
        if not is_valid:
            self.step_failed[self.current_step_idx] = True
            self._update_navbar_appearance()
            QMessageBox.warning(self, "ยังไม่ผ่านการ Verify", f"ขั้นตอน {mod.step_title} ยังไม่ผ่านเงื่อนไข:\n{reason}")
            return

        # Mark current step as Success
        self.step_completed[self.current_step_idx] = True
        self.step_failed[self.current_step_idx] = False
        self.max_unlocked_step = max(self.max_unlocked_step, self.current_step_idx + 1)
        self._update_navbar_appearance()

        # Export step offsets
        exported = mod.export_offsets(selected, self.shared_state)
        self.collected_offsets.update(exported)

        # Move to next step or finish
        if self.current_step_idx < len(self.modules) - 1:
            self._load_step(self.current_step_idx + 1)
        else:
            # Reached end of pipeline!
            ret = QMessageBox.question(
                self,
                "🎉 สแกนครบทุกขั้นตอนแล้ว!",
                "ท่านต้องการบันทึก Offset ทั้งหมดลง config/offsets.json และอัปเดตระบบเลยหรือไม่?",
                QMessageBox.Yes | QMessageBox.No
            )
            if ret == QMessageBox.Yes:
                self._on_save_all_clicked()

    def _on_save_all_clicked(self):
        # รวบรวมจากทุกโมดูล
        for mod in self.modules:
            cand = mod.selected_candidate or (mod.candidates[0] if mod.candidates else {})
            exp = mod.export_offsets(cand, self.shared_state)
            self.collected_offsets.update(exp)

        success = self.offset_exporter.export_offsets(self.collected_offsets, dual_export=True)
        if success:
            QMessageBox.information(
                self,
                "💾 บันทึกสำเร็จ!",
                f"บันทึก Offset จำนวน {len(self.collected_offsets)} รายการลง config/offsets.json เรียบร้อยแล้ว!\n"
                "(และได้ทำการ Dual-Export อัปเดต persistence files เดิมควบคู่กันเรียบร้อย)"
            )
        else:
            QMessageBox.critical(self, "ข้อผิดพลาด", "ไม่สามารถบันทึกไฟล์ config/offsets.json ได้")

    def _show_offsets_hex_dialog(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("📋 Current Offsets (HEX)")
        dialog.resize(720, 520)
        dlg_layout = QVBoxLayout(dialog)
        dlg_layout.setContentsMargins(15, 15, 15, 15)

        title = QLabel("📑 รายการ Struct Offsets ทั้งหมด (Hexadecimal Format)", dialog)
        title.setStyleSheet("font-size: 14px; font-weight: bold; color: #61AFEF; margin-bottom: 5px;")
        dlg_layout.addWidget(title)

        offsets_data = self.offset_exporter.load_existing_offsets()
        hex_map = offsets_data.get("offsets_hex", {})

        table = QTableWidget(0, 3, dialog)
        table.setHorizontalHeaderLabels(["Offset Name", "HEX Value", "Decimal / Raw"])
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)

        for k, v in offsets_data.items():
            if k in ("updated_at", "build_fingerprint", "offsets_hex"):
                continue
            row = table.rowCount()
            table.insertRow(row)

            hex_val = hex_map.get(k)
            if hex_val is None:
                if isinstance(v, int) and not isinstance(v, bool):
                    hex_val = hex(v)
                elif isinstance(v, (list, tuple)):
                    hex_val = str([hex(x) if isinstance(x, int) and not isinstance(x, bool) else x for x in v])
                else:
                    hex_val = str(v)
            else:
                hex_val = str(hex_val)

            item_k = QTableWidgetItem(str(k))
            item_h = QTableWidgetItem(hex_val)
            item_h.setForeground(QColor("#98C379"))
            item_h.setFont(QFont("Consolas", 10, QFont.Bold))
            item_v = QTableWidgetItem(str(v))

            table.setItem(row, 0, item_k)
            table.setItem(row, 1, item_h)
            table.setItem(row, 2, item_v)

        dlg_layout.addWidget(table)
        btns = QDialogButtonBox(QDialogButtonBox.Ok, dialog)
        btns.accepted.connect(dialog.accept)
        dlg_layout.addWidget(btns)
        dialog.exec_()

    def _on_status_tick(self):
        self.game_ctx.refresh()
        self.lbl_game_status.setText(f"🎮 สถานะเกม: {self.game_ctx.cached_status}")

        cur_u = self.game_ctx.my_unit_ptr
        cur_name = (self.game_ctx.current_unit_name or "").strip()
        cur_cgame = self.game_ctx.cgame_ptr
        is_spawned = bool(cur_u and cur_name and cur_name not in ("Unknown", "None (In Hangar / Not Spawned)"))

        if is_spawned:
            rematch_detected = False
            # ตรวจจับเมื่อผู้เล่นเพิ่ง Spawn เข้าแมตช์ใหม่หลังจากเคยอยู่ใน Hangar หรือสลับพาหนะ/เปลี่ยน CGame
            if not self._last_spawned_unit_ptr:
                rematch_detected = True
            elif (cur_u != self._last_spawned_unit_ptr) or (cur_cgame != self._last_cgame_ptr):
                rematch_detected = True
            elif self._last_spawned_unit_name and cur_name != self._last_spawned_unit_name:
                rematch_detected = True

            self._last_spawned_unit_ptr = cur_u
            self._last_spawned_unit_name = cur_name
            self._last_cgame_ptr = cur_cgame

            if rematch_detected:
                self._handle_rematch_event(cur_u, cur_name, cur_cgame)
        else:
            # อยู่ใน Hangar หรือยังไม่เกิดตัว
            self._last_spawned_unit_ptr = 0
            self._prompted_unknown_unit = ""

        # Update preflight button states if in repair mode
        if self.current_mode == "repair":
            self._refresh_unit_binding_ui(reload_step=False)
            mod = self.modules[self.current_step_idx]
            ok, msg = mod.check_preflight(self.game_ctx, self.snapshot_db)
            self.btn_rescan.setEnabled(ok)
            if not ok:
                self.btn_next.setEnabled(False)
                self.step_failed[self.current_step_idx] = True
                self.lbl_preflight_banner.setText(f"⚠️ เงื่อนไขยังไม่พร้อม: {msg}")
                self.lbl_preflight_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828;")
                self._update_navbar_appearance()

    def _handle_rematch_event(self, cur_u, cur_name, cur_cgame):
        # 1. ตรวจสอบความถูกต้องของ CGame และอัปเดต shared_state ให้มีค่าพอยเตอร์สดใหม่ของแมตช์นี้เสมอ
        if not cur_cgame or (self.game_ctx.scanner and not mul.is_valid_ptr(mul._read_ptr(self.game_ctx.scanner, cur_cgame))):
            self.game_ctx.refresh(force=True)
            cur_cgame = self.game_ctx.cgame_ptr
            cur_u = self.game_ctx.my_unit_ptr
            cur_name = (self.game_ctx.current_unit_name or "").strip()

        self.shared_state["my_unit_ptr"] = cur_u
        self.shared_state["cgame_ptr"] = cur_cgame
        self.shared_state["my_unit_name"] = cur_name
        self.shared_state["my_unit_type"] = self.game_ctx.current_unit_type

        # 2. ล้าง Cached Candidates ของทุกขั้นตอน เพื่อบังคับให้สแกนหน่วยความจำสดใหม่
        for m in self.modules:
            m.candidates = []
            m.selected_candidate = None
            m.comparison_data = []

        # 3. ตรวจสอบว่าในฐานข้อมูลมี Snapshot ของพาหนะใหม่นี้หรือไม่
        all_snaps = self.snapshot_db.get_all_snapshots()
        matching_snap = next((s for s in all_snaps if is_unit_matched(s.get("vehicle_name", ""), cur_name)), None)

        if matching_snap:
            # สลับการผูกยูนิตไปยังพาหนะใหม่อัตโนมัติ (Auto-Switch & Bind)
            self.snapshot_db.set_binded_unit(cur_name)
            self._refresh_unit_binding_ui(reload_step=False)

            # Re-scan ขั้นตอนปัจจุบันทันที
            if self.current_mode == "repair":
                self._run_scan_for_current_step()
                self.lbl_preflight_banner.setText(
                    f"🔄 ตรวจพบการเกิดใหม่ (Re-match): '{cur_name}' | เชื่อมโยง Snapshot '{matching_snap['name']}' และ Re-scan เรียบร้อยแล้ว"
                )
                self.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
        else:
            # พาหนะใหม่ยังไม่มี Snapshot -> แสดง Pop-up Dialog ถามผู้ใช้ทันที
            if getattr(self, "_prompted_unknown_unit", "") != cur_name:
                self._prompted_unknown_unit = cur_name
                reply = QMessageBox.question(
                    self,
                    "🚗 ตรวจพบพาหนะใหม่ (New Vehicle Spawned)",
                    f"ตรวจพบว่าคุณเปลี่ยนพาหนะเป็น '{cur_name}' ({self.game_ctx.current_unit_type})\n"
                    f"แต่ยังไม่มีข้อมูล Snapshot บันทึกอยู่ในระบบ\n\n"
                    f"ต้องการสร้าง Snapshot ใหม่สำหรับ '{cur_name}' เดี๋ยวนี้หรือไม่?",
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.Yes
                )
                if reply == QMessageBox.Yes:
                    self._on_capture_snapshot()
                else:
                    self._refresh_unit_binding_ui(reload_step=False)
                    if self.current_mode == "repair":
                        self._run_scan_for_current_step()

    # ===================================================
    # Snapshot Mode Methods
    # ===================================================
    def _refresh_snapshots_table(self):
        snaps = self.snapshot_db.list_snapshots()
        self.table_snapshots.setRowCount(0)

        for s in snaps:
            row = self.table_snapshots.rowCount()
            self.table_snapshots.insertRow(row)
            self.table_snapshots.setItem(row, 0, QTableWidgetItem(str(s["id"])))
            self.table_snapshots.setItem(row, 1, QTableWidgetItem(s["name"]))
            self.table_snapshots.setItem(row, 2, QTableWidgetItem(s["vehicle_name"]))
            self.table_snapshots.setItem(row, 3, QTableWidgetItem(s["vehicle_type"].upper()))
            self.table_snapshots.setItem(row, 4, QTableWidgetItem(s["created_at"]))

    def _on_capture_snapshot(self):
        self.game_ctx.refresh(force=True)
        if not self.game_ctx.is_connected or not self.game_ctx.my_unit_ptr:
            QMessageBox.warning(self, "คำเตือน", "กรุณาเปิดเกมและเข้า Test Drive ก่อนกดบันทึก Snapshot")
            return

        vname = self.game_ctx.current_unit_name
        vtype = self.game_ctx.current_unit_type
        my_u = self.game_ctx.my_unit_ptr

        import src.utils.mul as mul
        import struct
        scanner = self.game_ctx.scanner
        cgame = self.game_ctx.cgame_ptr

        live_units_data = []
        my_unit_data = {
            "short_name": vname,
            "unit_id": 1,
            "state": 0,
            "team": 1,
        }

        if scanner and cgame:
            units = mul.get_all_units(scanner, cgame)
            # แยก ground กับ air และจัด My Unit เป็นลำดับแรกสุดของกลุ่มตนเองให้ตรงกับ Step 2
            ground_units = [u for u in units if not u[1]]
            air_units = [u for u in units if u[1]]

            is_player_air = (str(vtype).upper() == "AIR")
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
                default_name = "Player_Air" if (is_player and is_player_air) else ("Player_Tank" if is_player else f"Unit_{len(live_units_data)+1}")
                uname = dna.get("short_name") or default_name
                entry = {
                    "short_name": uname,
                    "unit_id": uid,
                    "state": ustate,
                    "team": uteam,
                    "pos": pos_list,
                    "is_air": is_air,
                    "is_player": is_player,
                    "ptr": u_ptr
                }
                live_units_data.append(entry)
                if is_player:
                    my_unit_data = {
                        "short_name": uname,
                        "unit_id": uid,
                        "state": ustate,
                        "team": uteam,
                        "pos": pos_list,
                        "is_air": is_player_air,
                        "unit_type": "air" if is_player_air else "ground"
                    }

        # Read live ballistics if available
        dyn_sp, dyn_mass, dyn_cal_mm, dyn_cd = 0.0, 0.0, 0.0, 0.0
        if scanner and cgame:
            try:
                dyn_sp, dyn_mass, dyn_cal_mm, dyn_cd = mul.get_dynamic_weapon_info(scanner, cgame)
            except Exception:
                pass

        ballistics_dict = {
            "speed": round(float(dyn_sp), 2) if dyn_sp > 50.0 else 795.0,
            "mass": round(float(dyn_mass), 3) if dyn_mass > 0.0 else 9.2,
            "caliber": round(float(dyn_cal_mm) / 1000.0, 4) if dyn_cal_mm > 0.0 else 0.085,
            "cx": round(float(dyn_cd), 4) if dyn_cd > 0.0 else 0.32,
            "max_distance": 10000.0,
        }

        bbox_dict = {
            "units": [
                {
                    "short_name": vname,
                    "dim": [3.0, 2.5, 6.0]
                }
            ]
        }

        # -------------------------------------------------------------
        # 🧬 Smart Merge กับ Snapshot เดิมเพื่อไม่ให้ข้อมูล All Units พัง
        # -------------------------------------------------------------
        existing_snaps = [s for s in self.snapshot_db.get_all_snapshots() if is_unit_matched(s.get("vehicle_name", ""), vname)]
        if existing_snaps:
            target_snap = existing_snaps[-1]
            snap_name = target_snap["name"]
            data_dict = target_snap.get("data", {}).copy()

            # อัปเดต my_unit เสมอ
            data_dict["my_unit"] = my_unit_data

            # อัปเดต all_units เฉพาะเมื่อของใหม่มีคุณภาพครบถ้วน หรือของเดิมว่างเปล่า
            old_all_units = data_dict.get("all_units", [])
            has_good_old_units = any("is_air" in u for u in old_all_units)
            if live_units_data:
                data_dict["all_units"] = live_units_data
            elif not has_good_old_units:
                data_dict["all_units"] = live_units_data

            if "ballistics" not in data_dict or not data_dict["ballistics"]:
                data_dict["ballistics"] = ballistics_dict
            if "bbox" not in data_dict or not data_dict["bbox"]:
                data_dict["bbox"] = bbox_dict

            confirm_title = "ยืนยันการอัปเดต Snapshot (Smart Re-snap)"
            confirm_msg = (
                f"พบ Snapshot เดิมของยูนิต '{vname}' ({snap_name})\n\n"
                f"ต้องการอัปเดตข้อมูล Snapshot เดิมใช่หรือไม่?\n"
                f"• ยูนิต: {vname} ({vtype})\n"
                f"• ยูนิตในแมพ: {len(data_dict.get('all_units', []))} ยูนิต (ตรวจจับ Air/Ground ชัดเจน)\n"
                f"• ขีปนาวุธ: Speed={data_dict.get('ballistics', {}).get('speed')} m/s"
            )
        else:
            snap_name = f"snapshot_{vname}_{len(self.snapshot_db.list_snapshots()) + 1}"
            data_dict = {
                "my_unit": my_unit_data,
                "all_units": live_units_data,
                "ballistics": ballistics_dict,
                "bbox": bbox_dict
            }
            confirm_title = "ยืนยันการบันทึก Snapshot ใหม่"
            confirm_msg = (
                f"ต้องการบันทึกจับภาพ Snapshot ใหม่ '{snap_name}' ใช่หรือไม่?\n\n"
                f"• ยูนิต: {vname} ({vtype})\n"
                f"• ยูนิตในแมพที่ตรวจพบ: {len(live_units_data)} ยูนิต\n"
                f"• ขีปนาวุธตรวจพบ: Speed={ballistics_dict['speed']} m/s"
            )

        reply = QMessageBox.question(self, confirm_title, confirm_msg, QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if reply != QMessageBox.Yes:
            return

        self.snapshot_db.save_snapshot(
            name=snap_name,
            vehicle_name=vname,
            vehicle_type=vtype,
            data_dict=data_dict
        )
        self.snapshot_db.set_binded_unit(vname)
        self._refresh_snapshots_table()
        self._refresh_unit_binding_ui(reload_step=False)
        QMessageBox.information(self, "สำเร็จ", f"บันทึก Snapshot '{snap_name}' สำหรับยูนิต '{vname}' และตั้งเป็น Binded Unit เรียบร้อยแล้ว!")
        if self.current_mode == "repair":
            self._load_step(self.current_step_idx)

    def _on_delete_snapshot(self):
        selected_rows = self.table_snapshots.selectionModel().selectedRows()
        if not selected_rows:
            QMessageBox.warning(self, "คำเตือน", "กรุณาเลือก Snapshot ที่ต้องการลบในตาราง")
            return

        row_idx = selected_rows[0].row()
        snap_id = int(self.table_snapshots.item(row_idx, 0).text())
        snap_name = self.table_snapshots.item(row_idx, 1).text()

        ret = QMessageBox.question(self, "ยืนยันการลบ", f"ต้องการลบ Snapshot '{snap_name}' ใช่หรือไม่?", QMessageBox.Yes | QMessageBox.No)
        if ret == QMessageBox.Yes:
            self.snapshot_db.delete_snapshot(snap_id)
            self._refresh_snapshots_table()

    def _on_clear_all_snapshots(self):
        snaps = self.snapshot_db.list_snapshots()
        if not snaps:
            QMessageBox.information(self, "แจ้งเตือน", "ไม่มีข้อมูล Snapshot ในระบบให้ลบ")
            return

        ret = QMessageBox.question(
            self,
            "⚠️ ยืนยันการล้างข้อมูลทั้งหมด",
            f"ต้องการลบ Snapshot ทั้งหมดในระบบ ({len(snaps)} รายการ) ใช่หรือไม่?\n\n"
            "⚠️ การกระทำนี้จะล้างข้อมูลตัวอย่างทั้งหมดและไม่สามารถย้อนกลับได้",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )
        if ret == QMessageBox.Yes:
            self.snapshot_db.clear_all_snapshots()
            self._refresh_snapshots_table()
            QMessageBox.information(self, "สำเร็จ", "ล้างข้อมูล Snapshot ทั้งหมดเรียบร้อยแล้ว!")

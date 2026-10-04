import math
import struct
import time
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QLabel, QHBoxLayout, QPushButton, QApplication, QProgressBar, QFrame
)
from PyQt5.QtCore import Qt, QTimer, pyqtSignal, QPointF
from PyQt5.QtGui import (
    QColor, QPainter, QBrush, QPen, QFont, QPolygonF, QLinearGradient, QPainterPath
)
import src.utils.mul as mul


class GroundMoveVerificationOverlay(QWidget):
    """
    Transparent 3D HUD Overlay สำหรับขั้นตอน getGroundMovements (Step 6):
    1. วาดเวกเตอร์ทิศทางหัวรถ (Forward Vector) และเวกเตอร์ความเร็ว 3 มิติ (3D Velocity Vector) ออกจากตัวรถบนจอเกมจริง
    2. นำทางผู้เล่นด้วย 3D Quest Indicators บนพื้นผิวโลก (World Space) พร้อมตัวบอกทิศทาง (Forward Path, Turn Indicators, Stop Zone)
    3. ตรวจสอบความถูกต้องและเสถียรภาพ (Ensure System) 3 เฟส:
       - Phase 1: ขับตรงไปข้างหน้า (Forward >= 8 km/h ต่อเนื่อง 45 เฟรม / 1.5s)
       - Phase 2: เลี้ยวรถเปลี่ยนทิศทาง (Steer Turning >= 8° ต่อเนื่อง 40 เฟรม / 1.3s)
       - Phase 3: เบรกหยุดรถนิ่งสนิท (Brake & Stop: speed < 0.5 km/h, pos_VEL Sync Δ < 40mm ต่อเนื่อง 50 เฟรม / 1.7s)
    """
    verifiedSignal = pyqtSignal(dict)

    def __init__(self, parent=None, controller=None):
        super().__init__(parent)
        self.controller = controller
        self.setWindowFlags(Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)

        # 3-Phase State Tracking
        self.current_phase = 0  # 0: Forward, 1: Steer, 2: Stop & pos_VEL, 3: Completed
        self.phase_max_duration = 30.0  # 30 วินาทีต่อเฟส (ไม่เร่งรีบ)
        self.phase_time_left = self.phase_max_duration
        self.phase_passed = [False, False, False]
        self.auto_close_counter = 4.0
        self.is_completed = False

        # Ensure System: เฟรมที่ตรวจพบเงื่อนไขถูกต้องต่อเนื่อง (Sustained Action Accumulator)
        self.ensure_frames = 0
        self.TARGET_FRAMES_P1 = 45  # 45 เฟรม (~1.5 วินาที ที่ 30 FPS) สำหรับขับตรง
        self.TARGET_FRAMES_P2 = 40  # 40 เฟรม (~1.3 วินาที) สำหรับเลี้ยว
        self.TARGET_FRAMES_P3 = 50  # 50 เฟรม (~1.7 วินาที) สำหรับหยุดนิ่งสนิท

        # Phase 1: Forward tracking
        self.max_speed_kmh = 0.0

        # Phase 2: Steer tracking
        self.initial_heading = None
        self.cur_heading_change = 0.0
        self.max_heading_change = 0.0

        # Phase 3: Stop & pos_VEL tracking
        self.cur_pos_delta_mm = 999.0

        # Live telemetry
        self.cur_pos = (0.0, 0.0, 0.0)
        self.cur_vel = (0.0, 0.0, 0.0)
        self.cur_speed_kmh = 0.0
        self.cur_heading_deg = 0.0
        self.forward_vec = (0.0, 0.0, 1.0)
        self.side_vec = (1.0, 0.0, 0.0)
        self.mov_ptr = 0
        self.vmat = None

        # ข้อมูลสำหรับแสดงผล Quest 3D
        self.anim_time = 0.0

        self.phases = [
            ("🎯 เควสที่ 1/3: กด W ขับเดินหน้าตรง (เป้าหมาย: ความเร็ว > 8 km/h ต่อเนื่อง 1.5 วินาที)", "#2196F3"),
            ("🔄 เควสที่ 2/3: กด A หรือ D หักเลี้ยวรถ (เป้าหมาย: มุมเปลี่ยน > 8° ขณะขับเคลื่อน)", "#FF9800"),
            ("⏹️ เควสที่ 3/3: กด S เบรกให้รถหยุดนิ่งสนิท (เป้าหมาย: ความเร็ว 0 km/h และ pos_VEL Sync Δ < 40mm)", "#4CAF50"),
        ]

        self._init_ui()

        # Update timer (30 Hz)
        self.update_timer = QTimer(self)
        self.update_timer.timeout.connect(self._on_update)
        self.update_timer.start(33)

    def _init_ui(self):
        screen = QApplication.primaryScreen()
        if screen:
            rect = screen.geometry()
            self.setGeometry(rect)
        else:
            self.setGeometry(0, 0, 1920, 1080)

        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(0, 16, 0, 0)
        main_layout.setAlignment(Qt.AlignTop | Qt.AlignHCenter)

        # -------------------------------------------------------------
        # Top HUD Banner Card
        # -------------------------------------------------------------
        self.hud_card = QWidget(self)
        self.hud_card.setFixedWidth(840)
        self.hud_card.setStyleSheet("""
            QWidget {
                background-color: rgba(20, 24, 32, 240);
                border: 2px solid #3E4451;
                border-radius: 12px;
            }
        """)

        card_layout = QVBoxLayout(self.hud_card)
        card_layout.setContentsMargins(20, 14, 20, 14)
        card_layout.setSpacing(8)

        # 1. Header Title Row
        header_row = QHBoxLayout()
        self.lbl_title = QLabel("🚜 GROUND MOVEMENT 3D VERIFICATION & QUEST GUIDE", self.hud_card)
        self.lbl_title.setStyleSheet("color: #61AFEF; font-size: 14px; font-weight: bold; border: none; background: transparent;")
        header_row.addWidget(self.lbl_title)
        header_row.addStretch()

        self.btn_reset = QPushButton("🔄 เริ่มเควสใหม่", self.hud_card)
        self.btn_reset.setCursor(Qt.PointingHandCursor)
        self.btn_reset.setStyleSheet("""
            QPushButton {
                background-color: #3B4048;
                color: #ABB2BF;
                font-weight: bold;
                border-radius: 4px;
                padding: 4px 10px;
                font-size: 11px;
                border: 1px solid #4B5263;
            }
            QPushButton:hover {
                background-color: #4B5263;
                color: #FFFFFF;
            }
        """)
        self.btn_reset.clicked.connect(self._reset_current_phase)
        header_row.addWidget(self.btn_reset)

        self.btn_close = QPushButton("✕ ปิด (ESC)", self.hud_card)
        self.btn_close.setCursor(Qt.PointingHandCursor)
        self.btn_close.setStyleSheet("""
            QPushButton {
                background-color: #C62828;
                color: white;
                font-weight: bold;
                border-radius: 4px;
                padding: 4px 12px;
                font-size: 11px;
                border: none;
            }
            QPushButton:hover {
                background-color: #E53935;
            }
        """)
        self.btn_close.clicked.connect(self.close)
        header_row.addWidget(self.btn_close)
        card_layout.addLayout(header_row)

        # 2. Current Quest Instruction
        self.lbl_instruction = QLabel(self.phases[0][0], self.hud_card)
        self.lbl_instruction.setAlignment(Qt.AlignCenter)
        self.lbl_instruction.setStyleSheet(f"color: {self.phases[0][1]}; font-size: 15px; font-weight: bold; border: none; background: transparent;")
        card_layout.addWidget(self.lbl_instruction)

        # 3. Ensure Stability Progress Bar (หลอดความคืบหน้าการทดสอบความเสถียร)
        ensure_box = QVBoxLayout()
        ensure_box.setSpacing(3)
        self.lbl_ensure_status = QLabel("⚡ ความเสถียร (Ensure Progress): รอเริ่มขับ...", self.hud_card)
        self.lbl_ensure_status.setStyleSheet("color: #E5C07B; font-size: 12px; font-weight: bold; border: none; background: transparent;")
        ensure_box.addWidget(self.lbl_ensure_status)

        self.prog_ensure = QProgressBar(self.hud_card)
        self.prog_ensure.setRange(0, 100)
        self.prog_ensure.setValue(0)
        self.prog_ensure.setFixedHeight(10)
        self.prog_ensure.setTextVisible(False)
        self.prog_ensure.setStyleSheet("""
            QProgressBar {
                background-color: #1E2227;
                border: 1px solid #3E4451;
                border-radius: 4px;
            }
            QProgressBar::chunk {
                background-color: #61AFEF;
                border-radius: 3px;
            }
        """)
        ensure_box.addWidget(self.prog_ensure)
        card_layout.addLayout(ensure_box)

        # 4. Status Pills Row
        pills_row = QHBoxLayout()
        pills_row.setSpacing(8)

        self.pill_phase1 = QLabel("1. ขับเดินหน้า: ⏳ รอเริ่ม", self.hud_card)
        self.pill_phase1.setStyleSheet("background-color: #2C313A; color: #E5C07B; padding: 4px 10px; border-radius: 4px; font-size: 11px; font-weight: bold; border: none;")
        pills_row.addWidget(self.pill_phase1)

        self.pill_phase2 = QLabel("2. เลี้ยวรถ: ⏸️ รอดำเนินการ", self.hud_card)
        self.pill_phase2.setStyleSheet("background-color: #21252B; color: #5C6370; padding: 4px 10px; border-radius: 4px; font-size: 11px; font-weight: bold; border: none;")
        pills_row.addWidget(self.pill_phase2)

        self.pill_phase3 = QLabel("3. เบรกหยุดรถ: ⏸️ รอดำเนินการ", self.hud_card)
        self.pill_phase3.setStyleSheet("background-color: #21252B; color: #5C6370; padding: 4px 10px; border-radius: 4px; font-size: 11px; font-weight: bold; border: none;")
        pills_row.addWidget(self.pill_phase3)

        card_layout.addLayout(pills_row)

        # 5. Telemetry Line & Timer Countdown
        footer_row = QHBoxLayout()
        self.lbl_telemetry = QLabel("📡 กำลังเชื่อมต่อ Memory Scanner...", self.hud_card)
        self.lbl_telemetry.setStyleSheet("color: #ABB2BF; font-size: 11px; font-family: Consolas, monospace; border: none; background: transparent;")
        footer_row.addWidget(self.lbl_telemetry)

        footer_row.addStretch()

        self.lbl_timer = QLabel(f"⏱️ เวลาเหลือ: {self.phase_time_left:.0f}s", self.hud_card)
        self.lbl_timer.setStyleSheet("color: #98C379; font-size: 12px; font-weight: bold; border: none; background: transparent;")
        footer_row.addWidget(self.lbl_timer)

        card_layout.addLayout(footer_row)
        main_layout.addWidget(self.hud_card)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.close()
        else:
            super().keyPressEvent(event)

    def _reset_current_phase(self):
        self.phase_time_left = self.phase_max_duration
        self.ensure_frames = 0
        self.prog_ensure.setValue(0)
        if self.current_phase == 1:
            self.initial_heading = None
            self.max_heading_change = 0.0

    def _read_game_telemetry(self):
        """อ่านค่าพิกัด, เวกเตอร์ความเร็ว, และ View Matrix จาก Game Context"""
        if not self.controller or not self.controller.game_ctx:
            return None

        game_ctx = self.controller.game_ctx
        scanner = game_ctx.scanner
        cgame = game_ctx.cgame_ptr
        my_unit = game_ctx.my_unit_ptr

        if not scanner or not my_unit:
            return None

        # 1. พิกัดตัวรถ (Pos)
        pos = mul.get_unit_pos(scanner, my_unit)
        if not pos:
            return None

        # 2. เมทริกซ์การหมุน (Rot 3x3)
        # Dagor Engine Ground Units:
        # - Row 0 (r[0], r[1], r[2]) = Forward / Heading (แกนตามยาวของตัวรถ)
        # - Row 1 (r[3], r[4], r[5]) = Up (แกนขึ้นบน)
        # - Row 2 (r[6], r[7], r[8]) = Side / Lateral (แกนตามกว้างของตัวรถ)
        heading_deg = 0.0
        forward_vec = (0.0, 0.0, 1.0)
        side_vec = (1.0, 0.0, 0.0)

        raw_rot = scanner.read_mem(my_unit + mul.OFF_UNIT_ROTATION, 36)
        if raw_rot and len(raw_rot) == 36:
            r = struct.unpack("<9f", raw_rot)
            # Row 0: Hull Forward Heading
            fx, fy, fz = r[0], r[1], r[2]
            f_len = math.hypot(fx, fy, fz)
            if f_len > 1e-5:
                forward_vec = (fx / f_len, fy / f_len, fz / f_len)
            else:
                forward_vec = (fx, fy, fz)

            # Row 2: Hull Side (Right)
            sx, sy, sz = r[6], r[7], r[8]
            s_len = math.hypot(sx, sy, sz)
            if s_len > 1e-5:
                side_vec = (sx / s_len, sy / s_len, sz / s_len)
            else:
                side_vec = (sx, sy, sz)

            heading_deg = math.degrees(math.atan2(forward_vec[0], forward_vec[2])) % 360.0

        # 3. Kinematics Pointer (0x0D50) & Velocity (0x0068)
        vel = (0.0, 0.0, 0.0)
        speed_kmh = 0.0
        pos_delta_mm = 999.0
        mov_ptr = 0

        cand = self.controller.split_widget.get_selected_candidate() if hasattr(self.controller, "split_widget") else {}
        mov_off = cand.get("mov_off", 0x0D50) if cand else 0x0D50
        vel_off = cand.get("vel_off", 0x0068) if cand else 0x0068

        raw_mp = scanner.read_mem(my_unit + mov_off, 8)
        if raw_mp and len(raw_mp) == 8:
            mov_ptr = struct.unpack("<Q", raw_mp)[0]
            if mul.is_valid_ptr(mov_ptr):
                # Kinematics Pos Sync (mov_ptr + 0x10)
                raw_kp = scanner.read_mem(mov_ptr + 0x10, 24)
                if raw_kp and len(raw_kp) == 24 and pos:
                    kpx, kpy, kpz = struct.unpack("<ddd", raw_kp)
                    if all(math.isfinite(v) and abs(v) < 100000.0 for v in (kpx, kpy, kpz)):
                        pos_delta_mm = math.hypot(kpx - pos[0], kpy - pos[1], kpz - pos[2]) * 1000.0

                # Velocity (mov_ptr + vel_off)
                raw_v = scanner.read_mem(mov_ptr + vel_off, 24)
                if raw_v and len(raw_v) >= 24:
                    vx, vy, vz = struct.unpack("<ddd", raw_v[:24])
                    if all(math.isfinite(v) and abs(v) < 500.0 for v in (vx, vy, vz)):
                        vel = (vx, vy, vz)
                        speed_kmh = math.sqrt(vx * vx + vy * vy + vz * vz) * 3.6

        # 4. View Matrix สำหรับ World to Screen Projection
        vmat = mul.get_view_matrix(scanner, cgame)

        return {
            "pos": pos,
            "vel": vel,
            "speed_kmh": speed_kmh,
            "heading_deg": heading_deg,
            "pos_delta_mm": pos_delta_mm,
            "forward_vec": forward_vec,
            "side_vec": side_vec,
            "vmat": vmat,
            "mov_ptr": mov_ptr,
        }

    def _on_update(self):
        self.anim_time += 0.033
        data = self._read_game_telemetry()
        if not data or data["pos"] is None:
            self.lbl_telemetry.setText("⚠️ ไม่สามารถอ่านพิกัดตัวรถได้ — กรุณาเข้าเกม Test Drive")
            self.update()
            return

        self.cur_pos = data["pos"]
        self.cur_vel = data["vel"]
        self.cur_speed_kmh = data["speed_kmh"]
        self.cur_heading_deg = data["heading_deg"]
        self.cur_pos_delta_mm = data["pos_delta_mm"]
        self.forward_vec = data["forward_vec"]
        self.side_vec = data["side_vec"]
        self.mov_ptr = data["mov_ptr"]
        self.vmat = data["vmat"]

        dt = 0.033

        # อัปเดตข้อความ Telemetry ด้านล่าง HUD
        self.lbl_telemetry.setText(
            f"📍 Pos: ({self.cur_pos[0]:.1f}, {self.cur_pos[1]:.1f}, {self.cur_pos[2]:.1f}) | "
            f"⚡ Speed: {self.cur_speed_kmh:.1f} km/h | "
            f"🧭 Heading: {self.cur_heading_deg:.1f}° | "
            f"🎯 pos_VEL Δ: {self.cur_pos_delta_mm:.1f}mm"
        )

        if not self.is_completed:
            # นับถอยหลังแบบผ่อนคลาย (ไม่รีบร้อนตัดตก)
            self.phase_time_left = max(0.0, self.phase_time_left - dt)
            if self.phase_time_left <= 0:
                # หมดเวลาแต่ยังไม่ผ่าน -> ให้คำแนะนำแล้วยืดเวลาต่อ
                self.phase_time_left = self.phase_max_duration

            self.lbl_timer.setText(f"⏱️ เวลาที่เหลือ: {self.phase_time_left:.0f}s")

            # -------------------------------------------------------------
            # Workflow การตรวจสอบทั้ง 3 เฟสด้วยระบบ Ensure (สะสมความเสถียร)
            # -------------------------------------------------------------

            # เฟส 1: ขับเดินหน้า (Drive Forward)
            if self.current_phase == 0:
                self.max_speed_kmh = max(self.max_speed_kmh, self.cur_speed_kmh)

                # ตรวจสอบทิศทางความเร็วว่าตรงกับทิศหัวรถหรือไม่ (Dot Product)
                fx, fy, fz = self.forward_vec
                vx, vy, vz = self.cur_vel
                forward_dot = (fx * vx + fy * vy + fz * vz)
                is_driving_forward = self.cur_speed_kmh >= 8.0 and forward_dot > 0.5

                if is_driving_forward:
                    self.ensure_frames += 1
                else:
                    self.ensure_frames = max(0, self.ensure_frames - 2)

                ensure_pct = min(100, int((self.ensure_frames / self.TARGET_FRAMES_P1) * 100))
                self.prog_ensure.setValue(ensure_pct)

                sec_hold = (self.ensure_frames * 0.033)
                target_sec = (self.TARGET_FRAMES_P1 * 0.033)
                if is_driving_forward:
                    self.lbl_ensure_status.setText(f"⚡ กำลังขับตรงต่อเนื่อง: {sec_hold:.1f}s / {target_sec:.1f}s ({ensure_pct}%)")
                    self.lbl_ensure_status.setStyleSheet("color: #61AFEF; font-size: 12px; font-weight: bold; border: none; background: transparent;")
                    self.prog_ensure.setStyleSheet("QProgressBar::chunk { background-color: #61AFEF; border-radius: 3px; }")
                else:
                    self.lbl_ensure_status.setText(f"⚡ กด W ขับตรงไปข้างหน้า (> 8 km/h): ปัจจุบัน {self.cur_speed_kmh:.1f} km/h")
                    self.lbl_ensure_status.setStyleSheet("color: #E5C07B; font-size: 12px; font-weight: bold; border: none; background: transparent;")

                if self.ensure_frames >= self.TARGET_FRAMES_P1:
                    self.phase_passed[0] = True
                    self.pill_phase1.setText("1. ขับเดินหน้า: ✅ ผ่านเกณฑ์ (เสถียร)")
                    self.pill_phase1.setStyleSheet("background-color: #1E3A24; color: #98C379; padding: 4px 10px; border-radius: 4px; font-size: 11px; font-weight: bold; border: none;")
                    self._advance_phase(1)

            # เฟส 2: เลี้ยวรถ (Steer Turning)
            elif self.current_phase == 1:
                if self.initial_heading is None:
                    self.initial_heading = self.cur_heading_deg

                diff_head = abs(self.cur_heading_deg - self.initial_heading)
                if diff_head > 180.0:
                    diff_head = 360.0 - diff_head
                self.cur_heading_change = diff_head
                self.max_heading_change = max(self.max_heading_change, diff_head)

                # เลี้ยวขณะมีความเร็ว หรือหักเลี้ยวต่อเนื่องจนมุมเปลี่ยน > 8.0°
                is_steering_valid = (self.cur_heading_change >= 8.0) and (self.cur_speed_kmh >= 3.0 or self.max_heading_change >= 12.0)

                if is_steering_valid:
                    self.ensure_frames += 1
                else:
                    self.ensure_frames = max(0, self.ensure_frames - 1)

                ensure_pct = min(100, int((self.ensure_frames / self.TARGET_FRAMES_P2) * 100))
                self.prog_ensure.setValue(ensure_pct)

                if is_steering_valid:
                    self.lbl_ensure_status.setText(f"🔄 เลี้ยวรถสำเร็จ: เปลี่ยนมุมแล้ว {self.cur_heading_change:.1f}° (กำลังยืนยันความเสถียร {ensure_pct}%)")
                    self.lbl_ensure_status.setStyleSheet("color: #FF9800; font-size: 12px; font-weight: bold; border: none; background: transparent;")
                    self.prog_ensure.setStyleSheet("QProgressBar::chunk { background-color: #FF9800; border-radius: 3px; }")
                else:
                    self.lbl_ensure_status.setText(f"🔄 กด A หรือ D เลี้ยวรถ (เป้าหมาย: > 8°): เลี้ยวแล้ว {self.cur_heading_change:.1f}°")
                    self.lbl_ensure_status.setStyleSheet("color: #E5C07B; font-size: 12px; font-weight: bold; border: none; background: transparent;")

                if self.ensure_frames >= self.TARGET_FRAMES_P2:
                    self.phase_passed[1] = True
                    self.pill_phase2.setText("2. เลี้ยวรถ: ✅ ผ่านเกณฑ์ (เสถียร)")
                    self.pill_phase2.setStyleSheet("background-color: #1E3A24; color: #98C379; padding: 4px 10px; border-radius: 4px; font-size: 11px; font-weight: bold; border: none;")
                    self._advance_phase(2)

            # เฟส 3: เบรกหยุดรถ & pos_VEL Sync
            elif self.current_phase == 2:
                is_stopped_and_synced = (self.cur_speed_kmh < 0.5) and (self.cur_pos_delta_mm < 40.0)

                if is_stopped_and_synced:
                    self.ensure_frames += 1
                else:
                    self.ensure_frames = max(0, self.ensure_frames - 3)

                ensure_pct = min(100, int((self.ensure_frames / self.TARGET_FRAMES_P3) * 100))
                self.prog_ensure.setValue(ensure_pct)

                sec_hold = (self.ensure_frames * 0.033)
                target_sec = (self.TARGET_FRAMES_P3 * 0.033)
                if is_stopped_and_synced:
                    self.lbl_ensure_status.setText(f"⏹️ รถหยุดนิ่งสนิท & pos_VEL ซิงก์สมบูรณ์ (Δ={self.cur_pos_delta_mm:.1f}mm): {sec_hold:.1f}s / {target_sec:.1f}s")
                    self.lbl_ensure_status.setStyleSheet("color: #98C379; font-size: 12px; font-weight: bold; border: none; background: transparent;")
                    self.prog_ensure.setStyleSheet("QProgressBar::chunk { background-color: #98C379; border-radius: 3px; }")
                else:
                    self.lbl_ensure_status.setText(f"⏹️ กด S เบรกให้หยุดนิ่งสนิท: ปัจจุบัน {self.cur_speed_kmh:.1f} km/h (Δ={self.cur_pos_delta_mm:.1f}mm)")
                    self.lbl_ensure_status.setStyleSheet("color: #E5C07B; font-size: 12px; font-weight: bold; border: none; background: transparent;")

                if self.ensure_frames >= self.TARGET_FRAMES_P3:
                    self.phase_passed[2] = True
                    self.pill_phase3.setText(f"3. เบรกหยุดรถ: ✅ ผ่านเกณฑ์ (Δ={self.cur_pos_delta_mm:.1f}mm)")
                    self.pill_phase3.setStyleSheet("background-color: #1E3A24; color: #98C379; padding: 4px 10px; border-radius: 4px; font-size: 11px; font-weight: bold; border: none;")
                    self._on_all_phases_completed()

        else:
            # สำเร็จแล้ว นับถอยหลังปิด Overlay อัตโนมัติ
            self.auto_close_counter = max(0.0, self.auto_close_counter - dt)
            self.lbl_instruction.setText(f"🎉 ตรวจสอบสำเร็จสมบูรณ์ 100%! กำลังบันทึกผลและปิดใน {self.auto_close_counter:.1f}s...")
            self.lbl_instruction.setStyleSheet("color: #98C379; font-size: 15px; font-weight: bold; border: none; background: transparent;")
            if self.auto_close_counter <= 0:
                self.close()

        self.update()

    def _advance_phase(self, next_phase_idx):
        self.current_phase = next_phase_idx
        self.phase_time_left = self.phase_max_duration
        self.ensure_frames = 0
        self.prog_ensure.setValue(0)

        self.lbl_instruction.setText(self.phases[next_phase_idx][0])
        self.lbl_instruction.setStyleSheet(f"color: {self.phases[next_phase_idx][1]}; font-size: 15px; font-weight: bold; border: none; background: transparent;")

        if next_phase_idx == 1:
            self.initial_heading = None
            self.pill_phase2.setText("2. เลี้ยวรถ: ⏳ กำลังทดสอบ")
            self.pill_phase2.setStyleSheet("background-color: #2C313A; color: #FF9800; padding: 4px 10px; border-radius: 4px; font-size: 11px; font-weight: bold; border: none;")
        elif next_phase_idx == 2:
            self.pill_phase3.setText("3. เบรกหยุดรถ: ⏳ กำลังทดสอบ")
            self.pill_phase3.setStyleSheet("background-color: #2C313A; color: #4CAF50; padding: 4px 10px; border-radius: 4px; font-size: 11px; font-weight: bold; border: none;")

    def _on_all_phases_completed(self):
        self.is_completed = True
        self.current_phase = 3
        self.lbl_instruction.setText("🎉 การตรวจสอบ GroundMove สมบูรณ์ 100%! กำลังบันทึกผล...")
        self.lbl_instruction.setStyleSheet("color: #98C379; font-size: 16px; font-weight: bold; border: none; background: transparent;")
        self.prog_ensure.setValue(100)
        self.prog_ensure.setStyleSheet("QProgressBar::chunk { background-color: #98C379; border-radius: 3px; }")

        res_data = {
            "OFF_UNIT_X": 0x0D38,
            "OFF_UNIT_ROTATION": 0x0D14,
            "OFF_GROUND_MOVEMENT": 0x0D50,
            "OFF_GROUND_VEL": 0x0068,
            "speed_kmh": self.cur_speed_kmh,
            "pos_delta_mm": self.cur_pos_delta_mm,
        }
        self.verifiedSignal.emit(res_data)

    # -------------------------------------------------------------
    # 3D Math & Drawing Helpers
    # -------------------------------------------------------------
    def _draw_3d_circle(self, painter, center_pos, radius, color, width=2, segments=24):
        """วาดวงแหวน 3 มิติบนพื้นระนาบ X-Z รอบ center_pos"""
        cx, cy, cz = center_pos
        w_w = self.width()
        w_h = self.height()
        pts = []

        for i in range(segments + 1):
            theta = (2.0 * math.pi * i) / segments
            wx = cx + radius * math.cos(theta)
            wz = cz + radius * math.sin(theta)
            scr = mul.world_to_screen(self.vmat, wx, cy, wz, w_w, w_h)
            if scr and scr[2] > 0.1:
                pts.append(QPointF(scr[0], scr[1]))
            else:
                pts.append(None)

        pen = QPen(color, width, Qt.SolidLine)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)

        for i in range(len(pts) - 1):
            p1 = pts[i]
            p2 = pts[i + 1]
            if p1 and p2:
                painter.drawLine(p1, p2)

    def _draw_3d_chevron(self, painter, base_pos, fwd, side, length, width, color):
        """วาดลูกศรทรงบั้ง (Chevron) 3 มิติบนพื้นดิน ชี้ไปตาม fwd"""
        bx, by, bz = base_pos
        fx, fy, fz = fwd
        sx, sy, sz = side

        # จุดยอดด้านหน้า (Tip)
        tip_w = (bx + fx * length, by + fy * length, bz + fz * length)
        # ปีกซ้าย (Left Wing)
        left_w = (bx - sx * (width * 0.5), by, bz - sz * (width * 0.5))
        # ปีกขวา (Right Wing)
        right_w = (bx + sx * (width * 0.5), by, bz + sz * (width * 0.5))

        scr_tip = mul.world_to_screen(self.vmat, tip_w[0], tip_w[1], tip_w[2], self.width(), self.height())
        scr_l = mul.world_to_screen(self.vmat, left_w[0], left_w[1], left_w[2], self.width(), self.height())
        scr_r = mul.world_to_screen(self.vmat, right_w[0], right_w[1], right_w[2], self.width(), self.height())

        if scr_tip and scr_l and scr_r and scr_tip[2] > 0.1 and scr_l[2] > 0.1 and scr_r[2] > 0.1:
            pen = QPen(color, 3, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
            painter.setPen(pen)
            painter.drawLine(QPointF(scr_l[0], scr_l[1]), QPointF(scr_tip[0], scr_tip[1]))
            painter.drawLine(QPointF(scr_tip[0], scr_tip[1]), QPointF(scr_r[0], scr_r[1]))

    def _draw_3d_quest_badge(self, painter, world_pos, title, subtitle, progress_pct, theme_color):
        """วาดการ์ด 3D Quest Badge ลอยเหนือตำแหน่งในโลก World Space พร้อม Progress Bar"""
        scr = mul.world_to_screen(self.vmat, world_pos[0], world_pos[1], world_pos[2], self.width(), self.height())
        if not scr or scr[2] <= 0.1:
            return

        bx, by = int(scr[0]), int(scr[1])

        # เส้นแนวดิ่งเชื่อมจากพื้นขึ้นมาหาป้าย
        ground_scr = mul.world_to_screen(self.vmat, world_pos[0], world_pos[1] - 2.0, world_pos[2], self.width(), self.height())
        if ground_scr and ground_scr[2] > 0.1:
            gx, gy = int(ground_scr[0]), int(ground_scr[1])
            pen_stem = QPen(QColor(theme_color.red(), theme_color.green(), theme_color.blue(), 140), 1, Qt.DashLine)
            painter.setPen(pen_stem)
            painter.drawLine(gx, gy, bx, by)

        # ขนาดย่อ/ขยายตามระยะทางกล้อง (Perspective Scale)
        dist_factor = max(0.6, min(1.3, 25.0 / scr[2]))
        card_w = int(240 * dist_factor)
        card_h = int(62 * dist_factor)
        x0 = bx - card_w // 2
        y0 = by - card_h

        # กล่อง Badge พื้นหลัง
        painter.setBrush(QBrush(QColor(18, 22, 28, 230)))
        painter.setPen(QPen(theme_color, 2))
        painter.drawRoundedRect(x0, y0, card_w, card_h, 6, 6)

        # หัวข้อเควส
        font_title = QFont("sans-serif", max(8, int(10 * dist_factor)), QFont.Bold)
        painter.setFont(font_title)
        painter.setPen(theme_color)
        painter.drawText(x0 + 8, y0 + int(18 * dist_factor), title)

        # ข้อความย่อย
        font_sub = QFont("sans-serif", max(7, int(8.5 * dist_factor)))
        painter.setFont(font_sub)
        painter.setPen(QColor("#D8DEE9"))
        painter.drawText(x0 + 8, y0 + int(34 * dist_factor), subtitle)

        # หลอด Progress Bar ในการ์ด
        pb_x = x0 + 8
        pb_y = y0 + int(42 * dist_factor)
        pb_w = card_w - 16
        pb_h = int(8 * dist_factor)

        painter.setBrush(QBrush(QColor(30, 34, 42)))
        painter.setPen(Qt.NoPen)
        painter.drawRoundedRect(pb_x, pb_y, pb_w, pb_h, 2, 2)

        fill_w = int((pb_w * max(0, min(100, progress_pct))) / 100)
        if fill_w > 0:
            painter.setBrush(QBrush(theme_color))
            painter.drawRoundedRect(pb_x, pb_y, fill_w, pb_h, 2, 2)

    def paintEvent(self, event):
        """วาดเวกเตอร์ 3 มิติ และตัวบอกทิศทางเควส 3 มิติ (3D Quest Indicators) ลงบนหน้าจอเกมจริง"""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        if not hasattr(self, "vmat") or not self.vmat or not self.cur_pos:
            return

        screen_w = self.width()
        screen_h = self.height()

        px, py, pz = self.cur_pos
        vx, vy, vz = self.cur_vel
        fx, fy, fz = getattr(self, "forward_vec", (0.0, 0.0, 1.0))
        sx, sy, sz = getattr(self, "side_vec", (1.0, 0.0, 0.0))

        # 1. Project Tank Center Position onto Screen
        scr_origin = mul.world_to_screen(self.vmat, px, py, pz, screen_w, screen_h)
        if not scr_origin or scr_origin[2] <= 0.1:
            return

        ox, oy = int(scr_origin[0]), int(scr_origin[1])

        # -------------------------------------------------------------
        # 2. Hull Heading Forward Vector (เส้นบอกแนวหัวรถจริง)
        # แก้ไขจากเดิมที่ใช้ Row 2 (ชี้ไปด้านข้างซ้าย) มาเป็น Row 0 (ชี้ตรงไปข้างหน้าตัวรถจริง)
        # -------------------------------------------------------------
        f_len = 6.0  # ยาว 6.0 เมตรข้างหน้า
        f_tip = (px + fx * f_len, py + fy * f_len, pz + fz * f_len)
        scr_f_tip = mul.world_to_screen(self.vmat, f_tip[0], f_tip[1], f_tip[2], screen_w, screen_h)
        if scr_f_tip and scr_f_tip[2] > 0.1:
            fx_scr, fy_scr = int(scr_f_tip[0]), int(scr_f_tip[1])
            pen_f = QPen(QColor(229, 192, 123, 160), 2, Qt.DashLine)
            painter.setPen(pen_f)
            painter.drawLine(ox, oy, fx_scr, fy_scr)

            # Label ระบุชื่อเส้นประ เพื่อให้ผู้ใช้เข้าใจทันที ไม่ใช่เส้นประลอยๆ
            painter.setFont(QFont("Consolas", 9, QFont.Bold))
            painter.setPen(QColor(229, 192, 123, 220))
            painter.drawText(fx_scr + 6, fy_scr, "🧭 ทิศทางหัวรถ (Forward)")

        # -------------------------------------------------------------
        # 3. 3D Quest Move Direction Indicators ตามแต่ละเฟส
        # -------------------------------------------------------------
        ensure_pct = self.prog_ensure.value()

        # QUEST 1: ขับเดินหน้า (Forward) -> วาด 3D Ground Chevrons และ Waypoint Marker ข้างหน้า 18m
        if self.current_phase == 0:
            theme_blue = QColor("#2196F3")
            # วาดลูกศร Chevron บนพื้น 4 อันตามแนวหน้ารถ พร้อมแอนิเมชันเลื่อนไหลไปข้างหน้า
            anim_offset = (self.anim_time * 4.0) % 4.0
            for step in range(1, 5):
                dist = (step * 4.0) + anim_offset
                if dist < 22.0:
                    c_pos = (px + fx * dist, py - 0.2, pz + fz * dist)
                    # Fade out ตามระยะทาง
                    alpha = int(max(40, 220 - (dist * 8)))
                    c_color = QColor(33, 150, 243, alpha)
                    self._draw_3d_chevron(painter, c_pos, (fx, fy, fz), (sx, sy, sz), length=1.8, width=2.4, color=c_color)

            # 3D Waypoint Ring ที่ระยะ 18 เมตรข้างหน้า
            wp_pos = (px + fx * 18.0, py, pz + fz * 18.0)
            self._draw_3d_circle(painter, (wp_pos[0], wp_pos[1] - 0.2, wp_pos[2]), radius=2.2, color=QColor(33, 150, 243, 180), width=2)
            self._draw_3d_circle(painter, (wp_pos[0], wp_pos[1] - 0.2, wp_pos[2]), radius=1.0, color=QColor(97, 175, 239, 220), width=2)

            # 3D Quest Badge ลอยเหนือ Waypoint
            badge_pos = (wp_pos[0], wp_pos[1] + 2.0, wp_pos[2])
            dist_to_wp = math.hypot(wp_pos[0] - px, wp_pos[2] - pz)
            sub_txt = f"ระยะ {dist_to_wp:.1f}m | ความเร็วปัจจุบัน {self.cur_speed_kmh:.1f} km/h"
            self._draw_3d_quest_badge(painter, badge_pos, "🎯 QUEST 1: ขับตรงไปข้างหน้า (W)", sub_txt, ensure_pct, theme_blue)

        # QUEST 2: เลี้ยวรถ (Steer Turning) -> วาดลูกศรเลี้ยวซ้าย/ขวา 3 มิติ และองศาที่เปลี่ยนไป
        elif self.current_phase == 1:
            theme_orange = QColor("#FF9800")

            # วาดเส้นทางเลี้ยวซ้าย (Left Turn Indicator: กด A)
            left_pos = (px + fx * 7.0 - sx * 4.5, py - 0.2, pz + fz * 7.0 - sz * 4.5)
            # เวกเตอร์ชี้เลี้ยวซ้าย
            l_fwd = (fx * 0.7 - sx * 0.7, fy, fz * 0.7 - sz * 0.7)
            self._draw_3d_chevron(painter, left_pos, l_fwd, (fx, fy, fz), length=2.0, width=2.6, color=QColor(255, 152, 0, 180))

            # วาดเส้นทางเลี้ยวขวา (Right Turn Indicator: กด D)
            right_pos = (px + fx * 7.0 + sx * 4.5, py - 0.2, pz + fz * 7.0 + sz * 4.5)
            # เวกเตอร์ชี้เลี้ยวขวา
            r_fwd = (fx * 0.7 + sx * 0.7, fy, fz * 0.7 + sz * 0.7)
            self._draw_3d_chevron(painter, right_pos, r_fwd, (fx, fy, fz), length=2.0, width=2.6, color=QColor(255, 152, 0, 180))

            # 3D Quest Badge ลอยอยู่ข้างหน้า 10 เมตร
            badge_pos = (px + fx * 10.0, py + 2.2, pz + fz * 10.0)
            sub_txt = f"มุมที่เลี้ยวแล้ว: {self.cur_heading_change:.1f}° / 8.0° (กด A หรือ D)"
            self._draw_3d_quest_badge(painter, badge_pos, "🔄 QUEST 2: หักเลี้ยวพวงมาลัย (A/D)", sub_txt, ensure_pct, theme_orange)

        # QUEST 3: เบรกหยุดรถ (Brake & Stop) -> วาดวงแหวนโซนหยุดรถสีแดง 3 มิติรอบตัวรถ
        elif self.current_phase == 2:
            theme_green = QColor("#4CAF50")
            pulse_rad = 3.6 + 0.3 * math.sin(self.anim_time * 5.0)

            # วงแหวนโซนหยุดรถสีแดง/ส้ม
            self._draw_3d_circle(painter, (px, py - 0.2, pz), radius=pulse_rad, color=QColor(239, 83, 80, 200), width=3)
            self._draw_3d_circle(painter, (px, py - 0.2, pz), radius=2.2, color=QColor(76, 175, 80, 180), width=2)

            # 3D Quest Badge ลอยอยู่เหนือตัวรถ
            badge_pos = (px, py + 2.8, pz)
            sub_txt = f"ความเร็ว: {self.cur_speed_kmh:.1f} km/h ➔ 0.0 | pos_VEL Δ: {self.cur_pos_delta_mm:.1f}mm"
            self._draw_3d_quest_badge(painter, badge_pos, "⏹️ QUEST 3: กด S เบรกหยุดนิ่งสนิท", sub_txt, ensure_pct, theme_green)

        # -------------------------------------------------------------
        # 4. 3D Velocity Vector (เวกเตอร์ความเร็วจริงที่อ่านจาก OFF_GROUND_VEL)
        # -------------------------------------------------------------
        vel_mag = math.sqrt(vx * vx + vy * vy + vz * vz)
        if vel_mag > 0.05:
            # ยืดเวกเตอร์ตามความเร็วจริง เพื่อให้เห็นแนวการพุ่งอย่างชัดเจน
            scale_sec = 1.2
            v_world_tip = (px + vx * scale_sec, py + vy * scale_sec, pz + vz * scale_sec)
            scr_v_tip = mul.world_to_screen(self.vmat, v_world_tip[0], v_world_tip[1], v_world_tip[2], screen_w, screen_h)

            if scr_v_tip and scr_v_tip[2] > 0.1:
                tx, ty = int(scr_v_tip[0]), int(scr_v_tip[1])

                # สีเวกเตอร์: ส้มเมื่อกำลังเลี้ยว, ฟ้าเมื่อขับช้า, เขียวเมื่อถึงเป้าหมาย
                if self.current_phase == 1:
                    color_vec = QColor("#FF9800")
                elif self.cur_speed_kmh >= 8.0:
                    color_vec = QColor("#98C379")
                else:
                    color_vec = QColor("#61AFEF")

                # เส้นเวกเตอร์ความเร็ว
                pen_vec = QPen(color_vec, 4, Qt.SolidLine, Qt.RoundCap)
                painter.setPen(pen_vec)
                painter.drawLine(ox, oy, tx, ty)

                # หัวลูกศรเวกเตอร์
                angle = math.atan2(ty - oy, tx - ox)
                arrow_size = 14
                p1 = QPointF(tx, ty)
                p2 = QPointF(tx - arrow_size * math.cos(angle - math.pi / 6),
                             ty - arrow_size * math.sin(angle - math.pi / 6))
                p3 = QPointF(tx - arrow_size * math.cos(angle + math.pi / 6),
                             ty - arrow_size * math.sin(angle + math.pi / 6))

                painter.setBrush(QBrush(color_vec))
                painter.drawPolygon(QPolygonF([p1, p2, p3]))

                # ป้ายความเร็วที่ปลายลูกศร
                painter.setFont(QFont("Consolas", 11, QFont.Bold))
                painter.setPen(QColor("#FFFFFF"))
                painter.drawText(tx + 12, ty + 5, f"{self.cur_speed_kmh:.1f} km/h")

        # -------------------------------------------------------------
        # 5. Center Tank Diamond Reticle
        # -------------------------------------------------------------
        pen_ret = QPen(QColor(97, 175, 239, 200), 2)
        painter.setPen(pen_ret)
        painter.setBrush(Qt.NoBrush)
        painter.drawRect(ox - 8, oy - 8, 16, 16)
        painter.drawLine(ox - 14, oy, ox + 14, oy)
        painter.drawLine(ox, oy - 14, ox, oy + 14)

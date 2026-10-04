import math
import struct
import time
from PyQt5.QtWidgets import QWidget, QVBoxLayout, QLabel, QHBoxLayout, QPushButton, QApplication, QProgressBar
from PyQt5.QtCore import Qt, QTimer, pyqtSignal, QPointF
from PyQt5.QtGui import QColor, QPainter, QBrush, QPen, QFont, QPolygonF, QLinearGradient
import src.utils.mul as mul


class GroundMoveVerificationOverlay(QWidget):
    """
    Transparent 3D HUD Overlay สำหรับขั้นตอน getGroundMovements:
    1. วาดลูกศรเวกเตอร์ความเร็ว 3 มิติ (3D Velocity Vector) พุ่งออกจากตัวรถบนจอเกมจริงผ่าน View Matrix
    2. นำทางผู้เล่น 3 เฟส: ขับเดินหน้า (Drive Forward) > เลี้ยวซ้าย/ขวา (Steer) > เบรกหยุดนิ่ง (pos_VEL Sync)
    3. ตรวจสอบความถูกต้องของ OFF_GROUND_MOVEMENT (0x0D50) และ OFF_GROUND_VEL (0x0068) แบบ Real-time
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
        self.phase_time_left = 10.0
        self.phase_max_duration = 10.0
        self.phase_passed = [False, False, False]
        self.auto_close_counter = 3.0
        self.is_completed = False

        # Phase 1: Forward tracking
        self.max_speed_kmh = 0.0

        # Phase 2: Steer tracking
        self.initial_heading = None
        self.max_heading_change = 0.0

        # Phase 3: Stop & pos_VEL tracking
        self.stop_pos_delta = 999.0
        self.stopped_stable_frames = 0

        # Live telemetry
        self.cur_pos = (0.0, 0.0, 0.0)
        self.cur_vel = (0.0, 0.0, 0.0)
        self.cur_speed_kmh = 0.0
        self.cur_heading_deg = 0.0
        self.cur_pos_delta_mm = 0.0
        self.mov_ptr = 0

        self.phases = [
            ("🚗 ขั้นตอนที่ 1/3: กด W ขับเดินหน้าตรง (เป้าหมาย: > 8 km/h)", "#2196F3"),
            ("🔄 ขั้นตอนที่ 2/3: กด A หรือ D เลี้ยวรถ (เป้าหมาย: เปลี่ยนทิศทาง > 6°)", "#FF9800"),
            ("⏹️ ขั้นตอนที่ 3/3: กด S เบรกให้รถหยุดนิ่ง (เป้าหมาย: pos_VEL Sync Δ < 50mm)", "#4CAF50"),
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
        main_layout.setContentsMargins(0, 20, 0, 0)
        main_layout.setAlignment(Qt.AlignTop | Qt.AlignHCenter)

        # -------------------------------------------------------------
        # Top HUD Banner Card
        # -------------------------------------------------------------
        self.hud_card = QWidget(self)
        self.hud_card.setFixedWidth(780)
        self.hud_card.setStyleSheet("""
            QWidget {
                background-color: rgba(22, 27, 34, 235);
                border: 2px solid #3E4451;
                border-radius: 10px;
            }
        """)

        card_layout = QVBoxLayout(self.hud_card)
        card_layout.setContentsMargins(18, 12, 18, 14)
        card_layout.setSpacing(6)

        # Header Title Row
        header_row = QHBoxLayout()
        self.lbl_title = QLabel("🚜 GROUND MOVEMENT 3D VERIFICATION HUD", self.hud_card)
        self.lbl_title.setStyleSheet("color: #61AFEF; font-size: 14px; font-weight: bold; border: none; background: transparent;")
        header_row.addWidget(self.lbl_title)
        header_row.addStretch()

        self.btn_close = QPushButton("✕ ปิด (ESC)", self.hud_card)
        self.btn_close.setCursor(Qt.PointingHandCursor)
        self.btn_close.setStyleSheet("""
            QPushButton {
                background-color: #C62828;
                color: white;
                font-weight: bold;
                border-radius: 4px;
                padding: 3px 10px;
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

        # Current Phase Instruction
        self.lbl_instruction = QLabel(self.phases[0][0], self.hud_card)
        self.lbl_instruction.setAlignment(Qt.AlignCenter)
        self.lbl_instruction.setStyleSheet(f"color: {self.phases[0][1]}; font-size: 15px; font-weight: bold; border: none; background: transparent;")
        card_layout.addWidget(self.lbl_instruction)

        # Progress Countdown Bar
        self.prog_bar = QProgressBar(self.hud_card)
        self.prog_bar.setRange(0, 100)
        self.prog_bar.setValue(100)
        self.prog_bar.setTextVisible(False)
        self.prog_bar.setFixedHeight(6)
        self.prog_bar.setStyleSheet("""
            QProgressBar {
                background-color: #21252B;
                border: none;
                border-radius: 3px;
            }
            QProgressBar::chunk {
                background-color: #61AFEF;
                border-radius: 3px;
            }
        """)
        card_layout.addWidget(self.prog_bar)

        # Status Pills Row
        pills_row = QHBoxLayout()
        pills_row.setSpacing(8)

        self.pill_phase1 = QLabel("1. ขับเดินหน้า (Forward): ⏳ รอเริ่ม", self.hud_card)
        self.pill_phase1.setStyleSheet("background-color: #2C313A; color: #E5C07B; padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: bold; border: none;")
        pills_row.addWidget(self.pill_phase1)

        self.pill_phase2 = QLabel("2. เลี้ยวรถ (Steer): ⏸️ รอดำเนินการ", self.hud_card)
        self.pill_phase2.setStyleSheet("background-color: #21252B; color: #5C6370; padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: bold; border: none;")
        pills_row.addWidget(self.pill_phase2)

        self.pill_phase3 = QLabel("3. เบรกหยุดรถ (pos_VEL): ⏸️ รอดำเนินการ", self.hud_card)
        self.pill_phase3.setStyleSheet("background-color: #21252B; color: #5C6370; padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: bold; border: none;")
        pills_row.addWidget(self.pill_phase3)

        card_layout.addLayout(pills_row)

        # Telemetry Data Line
        self.lbl_telemetry = QLabel("📡 กำลังเชื่อมต่ออ่าน Memory...", self.hud_card)
        self.lbl_telemetry.setAlignment(Qt.AlignCenter)
        self.lbl_telemetry.setStyleSheet("color: #ABB2BF; font-size: 12px; font-family: Consolas, monospace; border: none; background: transparent;")
        card_layout.addWidget(self.lbl_telemetry)

        main_layout.addWidget(self.hud_card)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.close()
        else:
            super().keyPressEvent(event)

    def _read_game_telemetry(self):
        """อ่านค่าพิกัด, เวกเตอร์ความเร็ว, และ View Matrix จาก Game Context"""
        if not self.controller or not self.controller.game_ctx:
            return None, None, None, None, None

        game_ctx = self.controller.game_ctx
        scanner = game_ctx.scanner
        cgame = game_ctx.cgame_ptr
        my_unit = game_ctx.my_unit_ptr

        if not scanner or not my_unit:
            return None, None, None, None, None

        # 1. พิกัดตัวรถ (Pos)
        pos = mul.get_unit_pos(scanner, my_unit)

        # 2. เมทริกซ์การหมุน (Rot 3x3)
        heading_deg = 0.0
        forward_vec = (0.0, 0.0, 1.0)
        raw_rot = scanner.read_mem(my_unit + mul.OFF_UNIT_ROTATION, 36)
        if raw_rot and len(raw_rot) == 36:
            r = struct.unpack("<9f", raw_rot)
            # Row 2 (Z Forward)
            forward_vec = (r[6], r[7], r[8])
            heading_deg = math.degrees(math.atan2(r[6], r[8])) % 360.0

        # 3. Kinematics Pointer (0x0D50) & Velocity (0x0068)
        vel = (0.0, 0.0, 0.0)
        speed_kmh = 0.0
        pos_delta_mm = 999.0
        mov_ptr = 0

        # ตรวจสอบ Candidate ที่เลือกไว้ใน Step 6 หรือ Default 0x0D50
        cand = self.controller.split_widget.get_selected_candidate() if hasattr(self.controller, "split_widget") else {}
        mov_off = cand.get("mov_off", 0x0D50) if cand else 0x0D50
        vel_off = cand.get("vel_off", 0x0068) if cand else 0x0068

        raw_mp = scanner.read_mem(my_unit + mov_off, 8)
        if raw_mp and len(raw_mp) == 8:
            mov_ptr = struct.unpack("<Q", raw_mp)[0]
            if mul.is_valid_ptr(mov_ptr):
                # Kinematics Pos Sync
                raw_kp = scanner.read_mem(mov_ptr + 0x10, 24)
                if raw_kp and len(raw_kp) == 24 and pos:
                    kpx, kpy, kpz = struct.unpack("<ddd", raw_kp)
                    if all(math.isfinite(v) and abs(v) < 100000.0 for v in (kpx, kpy, kpz)):
                        pos_delta_mm = math.hypot(kpx - pos[0], kpy - pos[1], kpz - pos[2]) * 1000.0

                # Velocity
                raw_v = scanner.read_mem(mov_ptr + vel_off, 24)
                if raw_v and len(raw_v) >= 24:
                    vx, vy, vz = struct.unpack("<ddd", raw_v[:24])
                    if all(math.isfinite(v) and abs(v) < 500.0 for v in (vx, vy, vz)):
                        vel = (vx, vy, vz)
                        speed_kmh = math.sqrt(vx*vx + vy*vy + vz*vz) * 3.6

        # 4. View Matrix สำหรับ World to Screen Projection
        vmat = mul.get_view_matrix(scanner, cgame)

        return pos, vel, speed_kmh, heading_deg, pos_delta_mm, forward_vec, vmat, mov_ptr

    def _on_update(self):
        res = self._read_game_telemetry()
        if not res or res[0] is None:
            self.lbl_telemetry.setText("⚠️ ไม่สามารถอ่านพิกัดตัวรถได้ — กรุณาเข้าเกม Test Drive")
            self.update()
            return

        pos, vel, speed_kmh, heading_deg, pos_delta_mm, forward_vec, vmat, mov_ptr = res
        self.cur_pos = pos
        self.cur_vel = vel
        self.cur_speed_kmh = speed_kmh
        self.cur_heading_deg = heading_deg
        self.cur_pos_delta_mm = pos_delta_mm
        self.mov_ptr = mov_ptr
        self.vmat = vmat
        self.forward_vec = forward_vec

        dt = 0.033  # ~30 Hz tick

        # อัปเดตข้อความ Telemetry
        self.lbl_telemetry.setText(
            f"📍 Pos: ({pos[0]:.1f}, {pos[1]:.1f}, {pos[2]:.1f}) | "
            f"⚡ Speed: {speed_kmh:.1f} km/h | "
            f"🧭 Heading: {heading_deg:.1f}° | "
            f"🎯 pos_VEL Δ: {pos_delta_mm:.1f}mm"
        )

        if not self.is_completed:
            # -------------------------------------------------------------
            # Workflow การตรวจสอบทั้ง 3 เฟส
            # -------------------------------------------------------------
            self.phase_time_left = max(0.0, self.phase_time_left - dt)
            prog_val = int((self.phase_time_left / self.phase_max_duration) * 100)
            self.prog_bar.setValue(prog_val)

            # เฟส 1: ขับเดินหน้า (Forward)
            if self.current_phase == 0:
                self.max_speed_kmh = max(self.max_speed_kmh, speed_kmh)
                # ตรวจจับว่ารถขับไปข้างหน้า (ความเร็ว > 8.0 km/h)
                if speed_kmh >= 8.0:
                    self.phase_passed[0] = True
                    self.pill_phase1.setText("1. ขับเดินหน้า: ✅ ผ่านเกณฑ์ (>8 km/h)")
                    self.pill_phase1.setStyleSheet("background-color: #1E3A24; color: #98C379; padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: bold; border: none;")
                    self._advance_phase(1)
                elif self.phase_time_left <= 0:
                    # Timeout -> รีเซ็ตให้ลองใหม่
                    self.phase_time_left = self.phase_max_duration

            # เฟส 2: เลี้ยวซ้าย/ขวา (Steer)
            elif self.current_phase == 1:
                if self.initial_heading is None:
                    self.initial_heading = heading_deg
                diff_head = abs(heading_deg - self.initial_heading)
                if diff_head > 180.0:
                    diff_head = 360.0 - diff_head
                self.max_heading_change = max(self.max_heading_change, diff_head)

                if self.max_heading_change >= 6.0 and speed_kmh >= 3.0:
                    self.phase_passed[1] = True
                    self.pill_phase2.setText("2. เลี้ยวรถ: ✅ ผ่านเกณฑ์ (>6°)")
                    self.pill_phase2.setStyleSheet("background-color: #1E3A24; color: #98C379; padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: bold; border: none;")
                    self._advance_phase(2)
                elif self.phase_time_left <= 0:
                    self.phase_time_left = self.phase_max_duration

            # เฟส 3: เบรกหยุดรถ & pos_VEL Sync
            elif self.current_phase == 2:
                if speed_kmh < 1.0 and pos_delta_mm < 50.0:
                    self.stopped_stable_frames += 1
                else:
                    self.stopped_stable_frames = 0

                # หยุดนิ่งติดต่อกันอย่างน้อย 15 เฟรม (~0.5 วินาที)
                if self.stopped_stable_frames >= 15:
                    self.phase_passed[2] = True
                    self.pill_phase3.setText(f"3. เบรกหยุดรถ: ✅ ผ่านเกณฑ์ (Δ={pos_delta_mm:.1f}mm)")
                    self.pill_phase3.setStyleSheet("background-color: #1E3A24; color: #98C379; padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: bold; border: none;")
                    self._on_all_phases_completed()

        else:
            # สำเร็จแล้ว นับถอยหลังปิด Overlay อัตโนมัติ
            self.auto_close_counter = max(0.0, self.auto_close_counter - dt)
            self.lbl_instruction.setText(f"🎉 VERIFICATION SUCCESSFUL! กำลังปิดใน {self.auto_close_counter:.1f}s...")
            if self.auto_close_counter <= 0:
                self.close()

        self.update()

    def _advance_phase(self, next_phase_idx):
        self.current_phase = next_phase_idx
        self.phase_time_left = self.phase_max_duration
        self.prog_bar.setStyleSheet(f"""
            QProgressBar {{
                background-color: #21252B;
                border: none;
                border-radius: 3px;
            }}
            QProgressBar::chunk {{
                background-color: {self.phases[next_phase_idx][1]};
                border-radius: 3px;
            }}
        """)
        self.lbl_instruction.setText(self.phases[next_phase_idx][0])
        self.lbl_instruction.setStyleSheet(f"color: {self.phases[next_phase_idx][1]}; font-size: 15px; font-weight: bold; border: none; background: transparent;")

        if next_phase_idx == 1:
            self.pill_phase2.setText("2. เลี้ยวรถ: ⏳ กำลังทดสอบ")
            self.pill_phase2.setStyleSheet("background-color: #2C313A; color: #E5C07B; padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: bold; border: none;")
        elif next_phase_idx == 2:
            self.pill_phase3.setText("3. เบรกหยุดรถ: ⏳ กำลังทดสอบ")
            self.pill_phase3.setStyleSheet("background-color: #2C313A; color: #E5C07B; padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: bold; border: none;")

    def _on_all_phases_completed(self):
        self.is_completed = True
        self.current_phase = 3
        self.lbl_instruction.setText("🎉 การตรวจสอบ GroundMove สมบูรณ์ 100%! กำลังบันทึกผล...")
        self.lbl_instruction.setStyleSheet("color: #98C379; font-size: 16px; font-weight: bold; border: none; background: transparent;")
        self.prog_bar.setValue(100)
        self.prog_bar.setStyleSheet("QProgressBar::chunk { background-color: #98C379; border-radius: 3px; }")

        # ส่งสัญญาณ Verify Complete ไปยัง Main Controller
        res_data = {
            "OFF_UNIT_X": 0x0D38,
            "OFF_UNIT_ROTATION": 0x0D14,
            "OFF_GROUND_MOVEMENT": 0x0D50,
            "OFF_GROUND_VEL": 0x0068,
            "speed_kmh": self.cur_speed_kmh,
            "pos_delta_mm": self.cur_pos_delta_mm,
        }
        self.verifiedSignal.emit(res_data)

    def paintEvent(self, event):
        """วาดเวกเตอร์ 3 มิติ (World-to-Screen) พุ่งออกจากตัวรถบนหน้าจอเกม"""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        if not hasattr(self, "vmat") or not self.vmat or not self.cur_pos:
            return

        screen_w = self.width()
        screen_h = self.height()

        px, py, pz = self.cur_pos
        vx, vy, vz = self.cur_vel
        fx, fy, fz = getattr(self, "forward_vec", (0, 0, 1))

        # 1. Project Tank Position onto Screen
        scr_origin = mul.world_to_screen(self.vmat, px, py, pz, screen_w, screen_h)
        if not scr_origin or scr_origin[2] <= 0:
            return

        ox, oy = int(scr_origin[0]), int(scr_origin[1])

        # 2. Draw Forward Direction Guide (Dashed Gold Line, Length = 5.0m)
        f_tip = (px + fx * 5.0, py + fy * 5.0, pz + fz * 5.0)
        scr_f_tip = mul.world_to_screen(self.vmat, f_tip[0], f_tip[1], f_tip[2], screen_w, screen_h)
        if scr_f_tip and scr_f_tip[2] > 0:
            fx_scr, fy_scr = int(scr_f_tip[0]), int(scr_f_tip[1])
            pen_f = QPen(QColor(229, 192, 123, 140), 2, Qt.DashLine)
            painter.setPen(pen_f)
            painter.drawLine(ox, oy, fx_scr, fy_scr)

        # 3. Draw 3D Velocity Vector (Solid Cyan / Green Arrow, Scaled with Speed)
        vel_mag = math.sqrt(vx*vx + vy*vy + vz*vz)
        if vel_mag > 0.05:
            # Scale vector so it is clearly visible (e.g. 1.0s ahead in world space)
            v_world_tip = (px + vx * 1.2, py + vy * 1.2, pz + vz * 1.2)
            scr_v_tip = mul.world_to_screen(self.vmat, v_world_tip[0], v_world_tip[1], v_world_tip[2], screen_w, screen_h)

            if scr_v_tip and scr_v_tip[2] > 0:
                tx, ty = int(scr_v_tip[0]), int(scr_v_tip[1])

                # Dynamic Color: Blue when slow, Green when target speed, Gold when steering
                color_vec = QColor("#61AFEF") if vel_mag < 2.0 else QColor("#98C379")

                # Line thickness proportional to speed
                pen_vec = QPen(color_vec, 4, Qt.SolidLine, Qt.RoundCap)
                painter.setPen(pen_vec)
                painter.drawLine(ox, oy, tx, ty)

                # Arrowhead at vector tip
                angle = math.atan2(ty - oy, tx - ox)
                arrow_size = 14
                p1 = QPointF(tx, ty)
                p2 = QPointF(tx - arrow_size * math.cos(angle - math.pi / 6),
                             ty - arrow_size * math.sin(angle - math.pi / 6))
                p3 = QPointF(tx - arrow_size * math.cos(angle + math.pi / 6),
                             ty - arrow_size * math.sin(angle + math.pi / 6))

                painter.setBrush(QBrush(color_vec))
                painter.drawPolygon(QPolygonF([p1, p2, p3]))

                # Speed Label at vector tip
                painter.setFont(QFont("Consolas", 11, QFont.Bold))
                painter.setPen(QColor("#FFFFFF"))
                painter.drawText(tx + 12, ty + 5, f"{self.cur_speed_kmh:.1f} km/h")

        # 4. Draw Center Tank Target Marker (Diamond Reticle at origin)
        pen_ret = QPen(QColor(97, 175, 239, 200), 2)
        painter.setPen(pen_ret)
        painter.setBrush(Qt.NoBrush)
        painter.drawRect(ox - 8, oy - 8, 16, 16)
        painter.drawLine(ox - 14, oy, ox + 14, oy)
        painter.drawLine(ox, oy - 14, ox, oy + 14)

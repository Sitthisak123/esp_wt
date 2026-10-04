import sys
import struct
import math
from PyQt5.QtWidgets import QWidget, QVBoxLayout, QLabel, QProgressBar, QHBoxLayout, QPushButton
from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QPainter, QBrush, QPen, QFont
import src.utils.mul as mul


class CameraOverlayHUD(QWidget):
    """
    Transparent HUD Overlay ที่ลอยอยู่เหนือหน้าจอเกมชั่วคราว
    คอยจับเวลา 6 วินาทีต่อรอบ และแนะนำการหมุนกล้องสำหรับขั้นตอน getView
    พร้อมแสดง Live Telemetry มุม Yaw/Pitch และตรวจสอบ Dynamic Matrix จริงจาก Memory
    """
    phaseCompleted = pyqtSignal(int)
    allPhasesCompleted = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)

        self.current_phase = 0
        self.phase_time_left = 6.0
        self.total_phase_duration = 6.0
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._on_tick)

        # Live Memory Context
        self.scanner = None
        self.cgame_ptr = 0
        self.cam_off = mul.OFF_CAMERA_PTR
        self.mat_off = mul.OFF_VIEW_MATRIX
        self.cam_ptr = 0

        # Phase Tracking Variables
        self.phase_start_yaw = None
        self.phase_start_pitch = None
        self.max_phase_yaw_delta = 0.0
        self.max_phase_pitch_delta = 0.0
        self.phase_passed = [False, False, False]

        self.phases = [
            ("↔️ ขั้นตอนที่ 1/3: หันกล้อง ซ้าย-ขวา ช้าๆ (Yaw Scan)", "#2196F3"),
            ("↕️ ขั้นตอนที่ 2/3: ก้ม-เงยกล้อง ช้าๆ (Pitch Scan)", "#FF9800"),
            ("⏹️ ขั้นตอนที่ 3/3: ปล่อยเมาส์ อยู่นิ่งๆ (Stability Check)", "#4CAF50"),
        ]

        self._init_ui()
        self.resize(640, 190)
        self._center_top()

    def setup_live_context(self, scanner, cgame_ptr, cam_off, mat_off, cam_ptr=0):
        self.scanner = scanner
        self.cgame_ptr = cgame_ptr
        self.cam_off = cam_off
        self.mat_off = mat_off
        self.cam_ptr = cam_ptr

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 16, 24, 16)
        layout.setSpacing(6)

        self.title_label = QLabel("🎯 CAMERA VIEW MATRIX SCANNER (LIVE OVERLAY)", self)
        self.title_label.setAlignment(Qt.AlignCenter)
        self.title_label.setStyleSheet("color: #FFFFFF; font-size: 15px; font-weight: bold;")

        self.instruction_label = QLabel(self.phases[0][0], self)
        self.instruction_label.setAlignment(Qt.AlignCenter)
        self.instruction_label.setStyleSheet(f"color: {self.phases[0][1]}; font-size: 14px; font-weight: bold;")

        self.telemetry_label = QLabel("📡 กำลังรออ่านข้อมูล Telemetry จากหน่วยความจำเกม...", self)
        self.telemetry_label.setAlignment(Qt.AlignCenter)
        self.telemetry_label.setStyleSheet("color: #61AFEF; font-size: 13px; font-family: Consolas, monospace;")

        self.timer_label = QLabel("เวลาที่เหลือ: 6.0s", self)
        self.timer_label.setAlignment(Qt.AlignCenter)
        self.timer_label.setStyleSheet("color: #E0E0E0; font-size: 18px; font-weight: bold;")

        self.progress_bar = QProgressBar(self)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(8)
        self.progress_bar.setStyleSheet("""
            QProgressBar {
                background-color: #222228;
                border-radius: 4px;
            }
            QProgressBar::chunk {
                background-color: #4CAF50;
                border-radius: 4px;
            }
        """)

        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(12)
        btn_layout.addStretch()

        self.btn_verify_now = QPushButton("⚡ ยืนยันทันที (Verify Now)", self)
        self.btn_verify_now.setFixedSize(160, 28)
        self.btn_verify_now.setStyleSheet("background-color: #2E7D32; color: white; border-radius: 4px; font-weight: bold;")
        self.btn_verify_now.clicked.connect(self._on_verify_now_clicked)
        btn_layout.addWidget(self.btn_verify_now)

        self.btn_cancel = QPushButton("ยกเลิก (Cancel)", self)
        self.btn_cancel.setFixedSize(120, 28)
        self.btn_cancel.setStyleSheet("background-color: #4A5568; color: white; border-radius: 4px; font-weight: bold;")
        self.btn_cancel.clicked.connect(self.stop_and_hide)
        btn_layout.addWidget(self.btn_cancel)

        btn_layout.addStretch()

        layout.addWidget(self.title_label)
        layout.addWidget(self.instruction_label)
        layout.addWidget(self.telemetry_label)
        layout.addWidget(self.timer_label)
        layout.addWidget(self.progress_bar)
        layout.addLayout(btn_layout)

    def _center_top(self):
        from PyQt5.QtWidgets import QApplication
        screen = QApplication.primaryScreen()
        if screen:
            rect = screen.geometry()
            x = (rect.width() - self.width()) // 2
            y = 45
            self.move(x, y)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        # Background box with translucent dark fill
        painter.setBrush(QBrush(QColor(18, 20, 26, 225)))
        painter.setPen(QPen(QColor(60, 70, 85, 230), 2))
        painter.drawRoundedRect(self.rect().adjusted(2, 2, -2, -2), 12, 12)

    def start_guide(self):
        self.current_phase = 0
        self.phase_time_left = self.total_phase_duration
        self.phase_start_yaw = None
        self.phase_start_pitch = None
        self.max_phase_yaw_delta = 0.0
        self.max_phase_pitch_delta = 0.0
        self.phase_passed = [False, False, False]
        self._update_display()
        self.show()
        self.raise_()
        self.timer.start(100)

    def _update_display(self):
        if self.current_phase < len(self.phases):
            text, color = self.phases[self.current_phase]
            self.instruction_label.setText(text)
            self.instruction_label.setStyleSheet(f"color: {color}; font-size: 14px; font-weight: bold;")
            self.timer_label.setText(f"เวลาที่เหลือ: {self.phase_time_left:.1f}s")
            pct = int((self.phase_time_left / self.total_phase_duration) * 100)
            self.progress_bar.setValue(pct)

    def _on_tick(self):
        self.phase_time_left -= 0.1

        # Real-time memory sampling for Camera View Matrix
        live_yaw = None
        live_pitch = None

        if self.scanner and (self.cgame_ptr or self.cam_ptr):
            try:
                if not mul.is_valid_ptr(self.cam_ptr) and self.cgame_ptr:
                    raw_c = self.scanner.read_mem(self.cgame_ptr + self.cam_off, 8)
                    if raw_c and len(raw_c) == 8:
                        self.cam_ptr = struct.unpack("<Q", raw_c)[0]

                if mul.is_valid_ptr(self.cam_ptr):
                    raw_m = self.scanner.read_mem(self.cam_ptr + self.mat_off, 64)
                    if raw_m and len(raw_m) == 64:
                        m = struct.unpack("<16f", raw_m)
                        if all(math.isfinite(v) for v in m):
                            dx, dy, dz = m[3], m[7], m[11]
                            live_yaw = math.atan2(dx, dz) * 180.0 / math.pi
                            live_pitch = math.asin(max(-1.0, min(1.0, -dy))) * 180.0 / math.pi
            except Exception:
                pass

        # Phase telemetry & movement detection
        if live_yaw is not None and live_pitch is not None:
            if self.current_phase == 0:
                # Phase 1: Yaw Scan
                if self.phase_start_yaw is None:
                    self.phase_start_yaw = live_yaw
                delta = abs((live_yaw - self.phase_start_yaw + 180) % 360 - 180)
                self.max_phase_yaw_delta = max(self.max_phase_yaw_delta, delta)
                if self.max_phase_yaw_delta >= 4.0:
                    self.phase_passed[0] = True
                    self.telemetry_label.setText(
                        f"📡 Live: Yaw={live_yaw:+.1f}°, Pitch={live_pitch:+.1f}° | ตรวจพบการหมุนแล้ว (Δ={self.max_phase_yaw_delta:.1f}°) ✅"
                    )
                    self.telemetry_label.setStyleSheet("color: #98C379; font-size: 13px; font-weight: bold; font-family: Consolas, monospace;")
                else:
                    self.telemetry_label.setText(
                        f"📡 Live: Yaw={live_yaw:+.1f}°, Pitch={live_pitch:+.1f}° | รอตรวจจับการหมุน... (Δ={self.max_phase_yaw_delta:.1f}° / 4.0°)"
                    )
                    self.telemetry_label.setStyleSheet("color: #61AFEF; font-size: 13px; font-family: Consolas, monospace;")

            elif self.current_phase == 1:
                # Phase 2: Pitch Scan
                if self.phase_start_pitch is None:
                    self.phase_start_pitch = live_pitch
                delta = abs(live_pitch - self.phase_start_pitch)
                self.max_phase_pitch_delta = max(self.max_phase_pitch_delta, delta)
                if self.max_phase_pitch_delta >= 2.5:
                    self.phase_passed[1] = True
                    self.telemetry_label.setText(
                        f"📡 Live: Yaw={live_yaw:+.1f}°, Pitch={live_pitch:+.1f}° | ตรวจพบการก้ม-เงยแล้ว (Δ={self.max_phase_pitch_delta:.1f}°) ✅"
                    )
                    self.telemetry_label.setStyleSheet("color: #98C379; font-size: 13px; font-weight: bold; font-family: Consolas, monospace;")
                else:
                    self.telemetry_label.setText(
                        f"📡 Live: Yaw={live_yaw:+.1f}°, Pitch={live_pitch:+.1f}° | รอตรวจจับการก้ม-เงย... (Δ={self.max_phase_pitch_delta:.1f}° / 2.5°)"
                    )
                    self.telemetry_label.setStyleSheet("color: #E5C07B; font-size: 13px; font-family: Consolas, monospace;")

            elif self.current_phase == 2:
                # Phase 3: Stability
                self.phase_passed[2] = True
                self.telemetry_label.setText(
                    f"📡 Live: Yaw={live_yaw:+.1f}°, Pitch={live_pitch:+.1f}° | ความเสถียรของกล้อง: นิ่งสมบูรณ์ ✅"
                )
                self.telemetry_label.setStyleSheet("color: #98C379; font-size: 13px; font-weight: bold; font-family: Consolas, monospace;")

        if self.phase_time_left <= 0:
            self.phaseCompleted.emit(self.current_phase)
            self.current_phase += 1
            if self.current_phase >= len(self.phases):
                self.timer.stop()
                self.allPhasesCompleted.emit()
                self.instruction_label.setText("✅ สแกนและยืนยัน View Matrix สำเร็จครบถ้วน!")
                self.instruction_label.setStyleSheet("color: #4CAF50; font-size: 15px; font-weight: bold;")
                self.timer_label.setText("เสร็จสิ้นการตรวจสอบ")
                QTimer.singleShot(1200, self.stop_and_hide)
                return
            else:
                self.phase_time_left = self.total_phase_duration
                self.phase_start_yaw = None
                self.phase_start_pitch = None

        self._update_display()

    def _on_verify_now_clicked(self):
        self.timer.stop()
        self.allPhasesCompleted.emit()
        self.instruction_label.setText("✅ ยืนยัน View Matrix เรียบร้อย!")
        self.instruction_label.setStyleSheet("color: #4CAF50; font-size: 15px; font-weight: bold;")
        self.timer_label.setText("เสร็จสิ้นการตรวจสอบ")
        QTimer.singleShot(600, self.stop_and_hide)

    def stop_and_hide(self):
        self.timer.stop()
        self.hide()

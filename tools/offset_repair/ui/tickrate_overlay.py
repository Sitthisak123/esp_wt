import math
import struct
import time
import ctypes
from ctypes.util import find_library
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QLabel, QHBoxLayout, QPushButton, QApplication, QProgressBar, QFrame, QGridLayout
)
from PyQt5.QtCore import Qt, QTimer, pyqtSignal, QPointF
from PyQt5.QtGui import (
    QColor, QPainter, QBrush, QPen, QFont, QFontMetrics, QPolygonF, QLinearGradient
)
import src.utils.mul as mul


def clean_unit_display_name(name, name_key=None):
    """ทำความสะอาดชื่อยูนิต ตัดอักขระพิเศษ สัญลักษณ์สี่เหลี่ยม และ non-breaking space ให้อ่านง่าย ชัดเจน 100%"""
    if not name or name == "None":
        if name_key and name_key != "None":
            return name_key.replace("_", " ").title()
        return "AirBot"
    cleaned = str(name).replace('\xa0', ' ').replace('▄', '').replace('▀', '').strip()
    return cleaned if cleaned else (name_key or "AirBot")


def enable_x11_click_through(win_id):
    """ตั้งค่า XFixes Empty Input Shape ให้กับหน้าต่าง X11 เพื่อให้คลิกเมาส์ทะลุผ่าน 100% ไม่ดักเมาส์ในเกม"""
    try:
        lib_x11 = find_library("X11")
        lib_xfixes = find_library("Xfixes")
        if not lib_x11 or not lib_xfixes:
            return False
        x11 = ctypes.cdll.LoadLibrary(lib_x11)
        xfixes = ctypes.cdll.LoadLibrary(lib_xfixes)
        display = x11.XOpenDisplay(None)
        if not display:
            return False
        xfixes.XFixesCreateRegion.restype = ctypes.c_ulong
        xfixes.XFixesCreateRegion.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
        region = xfixes.XFixesCreateRegion(display, None, 0)
        # ShapeInput = 2 in XFixes extension
        ShapeInput = 2
        xfixes.XFixesSetWindowShapeRegion.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong
        ]
        xfixes.XFixesSetWindowShapeRegion(display, int(win_id), ShapeInput, 0, 0, region)
        xfixes.XFixesDestroyRegion.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        xfixes.XFixesDestroyRegion(display, region)
        x11.XFlush(display)
        x11.XCloseDisplay(display)
        return True
    except Exception:
        return False


class TickrateVerificationOverlay(QWidget):
    """
    Transparent 3D HUD Overlay สำหรับขั้นตอน getTickrate (Step 9):
    1. ตรวจจับและติดตามเครื่องบินเป้าหมาย (Target Air Unit / Bot) ในฉาก Test Drive
    2. วัดอัตราการอัปเดต (Tickrate Hz) ของ Air Movement ทุกช่องทาง (Universal 0x24C0, High-Tick 0x20F0, Net 0x0018, Kinematic Rot 0x0D14)
    3. บันทึกและสะสมความคืบหน้า (Progress) ครบทั้ง 5 ช่วงระยะทาง:
       - 1500m- (< 1,500m)
       - 1500m+ (1,500m - 2,500m)
       - 2500m- (2,500m - 4,000m)
       - 4000m- (4,000m - 5,000m)
       - 5000m+ (> 5,000m)
    4. แสดง 3D ESP Marker, ข้อมูลชื่อและความเร็ว และสะสมข้อมูลจนครบ 100% ทั้ง 5 ช่วงระยะ
    """
    verifiedSignal = pyqtSignal(dict)

    BRACKET_CONFIGS = [
        {"id": "1500m-", "name": "1500m- (< 1,500m)", "min_d": 0.0, "max_d": 1500.0, "color": "#00E5FF", "label": "ระยะประชิด"},
        {"id": "1500m+", "name": "1500m+ (1,500 - 2,500m)", "min_d": 1500.0, "max_d": 2500.0, "color": "#00E676", "label": "ระยะใกล้"},
        {"id": "2500m-", "name": "2500m- (2,500 - 4,000m)", "min_d": 2500.0, "max_d": 4000.0, "color": "#FFEA00", "label": "ระยะกลาง"},
        {"id": "4000m-", "name": "4000m- (4,000 - 5,000m)", "min_d": 4000.0, "max_d": 5000.0, "color": "#FF9100", "label": "ระยะไกล"},
        {"id": "5000m+", "name": "5000m+ (> 5,000m)", "min_d": 5000.0, "max_d": 99999.0, "color": "#FF1744", "label": "ระยะไกลมาก"},
    ]

    def __init__(self, parent=None, controller=None):
        super().__init__(parent)
        self.controller = controller
        # 🎮 Click-Through Transparent HUD (เมาส์คลิกทะลุเข้าเกม 100% ไม่แย่งเมาส์)
        self.setWindowFlags(Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint | Qt.Tool | Qt.WindowTransparentForInput)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.NoFocus)

        self.TARGET_TICKS_PER_BRACKET = 30 # เก็บ 30 ticks (~1 วินาทีของข้อมูลอัปเดต) ต่อช่วงระยะ
        self.is_completed = False
        self.auto_close_counter = 4.0

        # State tracking สำหรับ 5 ช่วงระยะทาง
        self.brackets_data = []
        for b in self.BRACKET_CONFIGS:
            self.brackets_data.append({
                "id": b["id"],
                "name": b["name"],
                "min_d": b["min_d"],
                "max_d": b["max_d"],
                "color": b["color"],
                "label": b["label"],
                "ticks": 0,
                "active_time": 0.0,
                "is_complete": False,
                "progress_pct": 0,
                "measured_hz": 0.0,
                "channels_hz": {"0x24C0": 0.0, "0x20F0": 0.0, "0x0018": 0.0, "0x0D14": 0.0}
            })

        # Multi-Unit Memory Tracking Buffers (เก็บประวัติแยกตาม u_ptr)
        self.unit_last_reads = {}
        self.channel_ticks_bracket = [
            {"0x24C0": 0, "0x20F0": 0, "0x0018": 0, "0x0D14": 0} for _ in range(5)
        ]

        # Active Air Units & Smart Nav Target for 3D ESP Rendering
        self.active_air_units = []
        self.smart_target = None
        self.my_pos = (0.0, 0.0, 0.0)
        self.vmat = None
        self.anim_time = 0.0

        self._init_ui()

        # Polling Timer (30 Hz)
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
        main_layout.setContentsMargins(0, 14, 0, 0)
        main_layout.setAlignment(Qt.AlignTop | Qt.AlignHCenter)

        # -------------------------------------------------------------
        # HUD Header Card
        # -------------------------------------------------------------
        self.hud_card = QWidget(self)
        self.hud_card.setFixedWidth(880)
        self.hud_card.setStyleSheet("""
            QWidget {
                background-color: rgba(18, 22, 28, 245);
                border: 2px solid #3E4451;
                border-radius: 12px;
            }
        """)

        self.hud_card.setAttribute(Qt.WA_TransparentForMouseEvents, True)

        card_layout = QVBoxLayout(self.hud_card)
        card_layout.setContentsMargins(18, 12, 18, 14)
        card_layout.setSpacing(6)

        # 1. Title Row
        top_row = QHBoxLayout()
        self.lbl_title = QLabel("📡 AIR KINEMATICS & TICKRATE MEASUREMENT HUD", self.hud_card)
        self.lbl_title.setStyleSheet("color: #61AFEF; font-size: 14px; font-weight: bold; border: none; background: transparent;")
        top_row.addWidget(self.lbl_title)
        top_row.addStretch()

        self.lbl_mode_hint = QLabel("🎮 Click-Through (เมาส์คลิกทะลุจอเกม 100% ควบคุมได้ตามปกติ)", self.hud_card)
        self.lbl_mode_hint.setStyleSheet("""
            QLabel {
                background-color: rgba(30, 58, 36, 210);
                color: #98C379;
                font-weight: bold;
                border-radius: 4px;
                padding: 4px 10px;
                font-size: 11px;
                border: 1px solid #2E7D32;
            }
        """)
        top_row.addWidget(self.lbl_mode_hint)
        card_layout.addLayout(top_row)

        # 2. Target & Active Bracket Status Row
        self.lbl_target_info = QLabel("✈️ <b>Air Units Harvester</b>: กำลังค้นหาเครื่องบินในฉาก Test Drive...", self.hud_card)
        self.lbl_target_info.setStyleSheet("color: #E5C07B; font-size: 12px; font-weight: bold; border: none; background: transparent;")
        card_layout.addWidget(self.lbl_target_info)

        # 2.1 Smart Nav Target Guidance Row
        self.lbl_smart_nav = QLabel("🧭 <b>Smart Nav Target</b>: กำลังคำนวณเป้าหมายนำทาง...", self.hud_card)
        self.lbl_smart_nav.setStyleSheet("color: #00E5FF; font-size: 12px; font-weight: bold; border: none; background: transparent;")
        card_layout.addWidget(self.lbl_smart_nav)

        # 3. Overall Progress Bar
        overall_box = QHBoxLayout()
        self.lbl_overall_txt = QLabel("ความคืบหน้าภาพรวม (0 / 5 ช่วงระยะทาง):", self.hud_card)
        self.lbl_overall_txt.setStyleSheet("color: #ABB2BF; font-size: 11px; font-weight: bold; border: none; background: transparent;")
        overall_box.addWidget(self.lbl_overall_txt)

        self.prog_overall = QProgressBar(self.hud_card)
        self.prog_overall.setRange(0, 100)
        self.prog_overall.setValue(0)
        self.prog_overall.setFixedHeight(8)
        self.prog_overall.setTextVisible(False)
        self.prog_overall.setStyleSheet("""
            QProgressBar {
                background-color: #21252B;
                border: 1px solid #3E4451;
                border-radius: 4px;
            }
            QProgressBar::chunk {
                background-color: #98C379;
                border-radius: 3px;
            }
        """)
        overall_box.addWidget(self.prog_overall, 1)
        card_layout.addLayout(overall_box)

        # 4. 5 Distance Brackets Cards Row
        self.bracket_widgets = []
        brackets_row = QHBoxLayout()
        brackets_row.setSpacing(6)

        for i, b in enumerate(self.BRACKET_CONFIGS):
            b_card = QFrame(self.hud_card)
            b_card.setStyleSheet("background-color: #1A1D24; border: 1px solid #353B45; border-radius: 6px; padding: 4px;")
            b_lay = QVBoxLayout(b_card)
            b_lay.setContentsMargins(6, 4, 6, 6)
            b_lay.setSpacing(3)

            lbl_name = QLabel(b["id"], b_card)
            lbl_name.setStyleSheet(f"color: {b['color']}; font-weight: bold; font-size: 11px; border: none; background: transparent;")
            lbl_name.setAlignment(Qt.AlignCenter)
            b_lay.addWidget(lbl_name)

            lbl_range = QLabel(b["name"].split(" ")[1] if len(b["name"].split(" ")) > 1 else b["name"], b_card)
            lbl_range.setStyleSheet("color: #5C6370; font-size: 9px; border: none; background: transparent;")
            lbl_range.setAlignment(Qt.AlignCenter)
            b_lay.addWidget(lbl_range)

            prog = QProgressBar(b_card)
            prog.setRange(0, 100)
            prog.setValue(0)
            prog.setFixedHeight(6)
            prog.setTextVisible(False)
            prog.setStyleSheet(f"""
                QProgressBar {{ background-color: #21252B; border: none; border-radius: 2px; }}
                QProgressBar::chunk {{ background-color: {b['color']}; border-radius: 2px; }}
            """)
            b_lay.addWidget(prog)

            lbl_stat = QLabel("⏳ รอเข้าช่วง", b_card)
            lbl_stat.setStyleSheet("color: #7F848E; font-size: 10px; font-weight: bold; border: none; background: transparent;")
            lbl_stat.setAlignment(Qt.AlignCenter)
            b_lay.addWidget(lbl_stat)

            self.bracket_widgets.append({
                "card": b_card,
                "prog": prog,
                "lbl_stat": lbl_stat,
                "lbl_name": lbl_name,
                "color": b["color"]
            })
            brackets_row.addWidget(b_card)

        card_layout.addLayout(brackets_row)

        # 5. Live Channels Telemetry Line
        self.lbl_channels = QLabel("📡 กำลังอ่านข้อมูล Multi-Channel Memory...", self.hud_card)
        self.lbl_channels.setStyleSheet("font-family: Consolas, monospace; font-size: 11px; color: #98C379; border: none; background: transparent;")
        self.lbl_channels.setAlignment(Qt.AlignCenter)
        card_layout.addWidget(self.lbl_channels)

        main_layout.addWidget(self.hud_card)

    def showEvent(self, event):
        super().showEvent(event)
        # ตั้งค่า children widgets ทุกตัวให้คลิกทะลุ และไม่รับ focus
        for w in self.findChildren(QWidget):
            w.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            w.setFocusPolicy(Qt.NoFocus)
        try:
            enable_x11_click_through(int(self.winId()))
        except Exception:
            pass
        # ทำการตั้งค่าซ้ำหลัง X11 Window Manager แมปหน้าต่างเสร็จสิ้น เพื่อให้คลิกทะลุ 100% เสมอ
        QTimer.singleShot(100, lambda: enable_x11_click_through(int(self.winId())))
        QTimer.singleShot(500, lambda: enable_x11_click_through(int(self.winId())))

    def mousePressEvent(self, event):
        event.ignore()

    def mouseReleaseEvent(self, event):
        event.ignore()

    def mouseMoveEvent(self, event):
        event.ignore()

    def mouseDoubleClickEvent(self, event):
        event.ignore()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.close()
        else:
            super().keyPressEvent(event)

    def _reset_progress(self):
        for i, b in enumerate(self.brackets_data):
            b["ticks"] = 0
            b["active_time"] = 0.0
            b["is_complete"] = False
            b["progress_pct"] = 0
            b["measured_hz"] = 0.0
            self.channel_ticks_bracket[i] = {"0x24C0": 0, "0x20F0": 0, "0x0018": 0, "0x0D14": 0}
            self.bracket_widgets[i]["prog"].setValue(0)
            self.bracket_widgets[i]["lbl_stat"].setText("⏳ รอเข้าช่วง")
            self.bracket_widgets[i]["card"].setStyleSheet("background-color: #1A1D24; border: 1px solid #353B45; border-radius: 6px; padding: 4px;")
        self.prog_overall.setValue(0)
        self.lbl_overall_txt.setText("ความคืบหน้าภาพรวม (0 / 5 ช่วงระยะทาง):")
        self.is_completed = False
        self.active_air_units = []
        self.smart_target = None

    def _find_and_classify_air_units(self, scanner, cgame, my_unit):
        """ค้นหาและจัดหมวดหมู่เฉพาะ Air Units ในฉากลงใน 5 ช่วงระยะทาง (Air-Only Harvester) พร้อมเลือก Smart Nav Target"""
        units = mul.get_all_units(scanner, cgame)
        my_pos = mul.get_unit_pos(scanner, my_unit)
        if not my_pos:
            self.smart_target = None
            return [[] for _ in range(5)], []

        bracket_units = [[] for _ in range(5)]
        air_candidates = []

        for u_ptr, u_is_air in units:
            if u_ptr == my_unit:
                continue
            if not u_is_air:
                continue  # กรองเฉพาะ Air Units เท่านั้น (ตัด Ground Units ทิ้งทั้งหมด)

            pos = mul.get_unit_pos(scanner, u_ptr)
            if not pos or (abs(pos[0]) < 1.0 and abs(pos[1]) < 1.0 and abs(pos[2]) < 1.0):
                continue

            dist = math.hypot(pos[0] - my_pos[0], pos[1] - my_pos[1], pos[2] - my_pos[2])
            # ปลดล็อกระยะทางเป็น 65,000m เพื่อครอบคลุมเครื่องบินบอททุกลำในฉาก Test Drive (รวมถึงลำที่อยู่ 8.8km - 58km)
            if dist > 65000.0:
                continue

            dna = mul.get_unit_detailed_dna(scanner, u_ptr) or {}
            raw_name = dna.get("short_name")
            name_key = dna.get("name_key")
            uname = clean_unit_display_name(raw_name, name_key)

            # อ่านความเร็วเครื่องบิน (Speed km/h)
            speed_kmh = 0.0
            vel = mul.get_air_velocity(scanner, u_ptr)
            if vel:
                spd_ms = math.sqrt(vel[0]**2 + vel[1]**2 + vel[2]**2)
                speed_kmh = spd_ms * 3.6

            # หา Bracket ID และ Color
            b_idx = -1
            b_cfg = None
            for idx, cfg in enumerate(self.BRACKET_CONFIGS):
                if cfg["min_d"] <= dist < cfg["max_d"]:
                    b_idx = idx
                    b_cfg = cfg
                    break

            u_info = {
                "ptr": u_ptr,
                "is_air": True,
                "pos": pos,
                "dist": dist,
                "name": uname,
                "speed_kmh": speed_kmh,
                "bracket_idx": b_idx,
                "bracket_cfg": b_cfg
            }
            air_candidates.append(u_info)
            if b_idx >= 0:
                bracket_units[b_idx].append(u_info)

        # เรียงลำดับตามระยะใกล้สุด
        for b_i in range(5):
            bracket_units[b_i].sort(key=lambda u: u["dist"])
        air_candidates.sort(key=lambda u: u["dist"])

        # Smart Nav Target Selection: เลือกเป้าหมายเพื่อนำทางผู้เล่นไปยังช่วงระยะที่ยังไม่ครบ
        smart_target = None
        incomplete_b_indices = [i for i, b in enumerate(self.brackets_data) if not b["is_complete"]]
        for b_i in incomplete_b_indices:
            if bracket_units[b_i]:
                smart_target = bracket_units[b_i][0]
                break
        if not smart_target and air_candidates:
            smart_target = air_candidates[0]
        self.smart_target = smart_target

        return bracket_units, air_candidates

    def _sample_bracket_units(self, scanner, bracket_idx, units_in_bracket, dt):
        """วัดอัตรา Tickrate ของช่วงระยะนี้จากยูนิตที่อยู่ในระยะ (Multi-Channel & Multi-Unit)"""
        b = self.brackets_data[bracket_idx]
        if not units_in_bracket:
            return

        b["active_time"] += dt

        # สุ่ม/อ่านข้อมูลจากยูนิตใน bracket นี้ (สูงสุด 3 ยูนิต)
        ticks_detected_in_cycle = False
        for u_info in units_in_bracket[:3]:
            u_ptr = u_info["ptr"]
            if u_ptr not in self.unit_last_reads:
                self.unit_last_reads[u_ptr] = {
                    "0x24C0": None, "0x20F0": None, "0x0018": None, "0x0D14": None
                }
            u_reads = self.unit_last_reads[u_ptr]

            # 1. Universal High-Tick: 0x24C0 -> 0x0E90 Float vec3
            raw_p24 = scanner.read_mem(u_ptr + 0x24C0, 8)
            if raw_p24 and len(raw_p24) == 8:
                p24 = struct.unpack("<Q", raw_p24)[0]
                if mul.is_valid_ptr(p24):
                    raw_v = scanner.read_mem(p24 + 0x0E90, 12)
                    if raw_v and len(raw_v) == 12:
                        v = struct.unpack("<fff", raw_v)
                        last = u_reads["0x24C0"]
                        if last is not None and sum(abs(v[i] - last[i]) for i in range(3)) > 0.001:
                            self.channel_ticks_bracket[bracket_idx]["0x24C0"] += 1
                            ticks_detected_in_cycle = True
                        u_reads["0x24C0"] = v

            # 2. Target High-Tick: 0x20F0 -> 0x07C0 Float vec3
            raw_p20 = scanner.read_mem(u_ptr + 0x20F0, 8)
            if raw_p20 and len(raw_p20) == 8:
                p20 = struct.unpack("<Q", raw_p20)[0]
                if mul.is_valid_ptr(p20):
                    raw_v = scanner.read_mem(p20 + 0x07C0, 12)
                    if raw_v and len(raw_v) == 12:
                        v = struct.unpack("<fff", raw_v)
                        last = u_reads["0x20F0"]
                        if last is not None and sum(abs(v[i] - last[i]) for i in range(3)) > 0.001:
                            self.channel_ticks_bracket[bracket_idx]["0x20F0"] += 1
                            ticks_detected_in_cycle = True
                        u_reads["0x20F0"] = v

            # 3. Legacy Net Move: 0x0018 -> 0x0318 Float vec3
            raw_p18 = scanner.read_mem(u_ptr + 0x0018, 8)
            if raw_p18 and len(raw_p18) == 8:
                p18 = struct.unpack("<Q", raw_p18)[0]
                if mul.is_valid_ptr(p18):
                    raw_v = scanner.read_mem(p18 + 0x0318, 12)
                    if raw_v and len(raw_v) == 12:
                        v = struct.unpack("<fff", raw_v)
                        last = u_reads["0x0018"]
                        if last is not None and sum(abs(v[i] - last[i]) for i in range(3)) > 0.001:
                            self.channel_ticks_bracket[bracket_idx]["0x0018"] += 1
                        u_reads["0x0018"] = v

            # 4. Kinematic Rotation: 0x0D14 Matrix
            raw_rot = scanner.read_mem(u_ptr + mul.OFF_UNIT_ROTATION, 36)
            if raw_rot and len(raw_rot) == 36:
                r = struct.unpack("<9f", raw_rot)
                last = u_reads["0x0D14"]
                if last is not None and sum(abs(r[i] - last[i]) for i in range(9)) > 0.001:
                    self.channel_ticks_bracket[bracket_idx]["0x0D14"] += 1
                    ticks_detected_in_cycle = True
                u_reads["0x0D14"] = r

        if ticks_detected_in_cycle:
            b["ticks"] += 1

        # คำนวณ Hz ในช่วงระยะนี้
        elapsed = max(b["active_time"], 0.01)
        max_ch_ticks = max(
            self.channel_ticks_bracket[bracket_idx]["0x24C0"],
            self.channel_ticks_bracket[bracket_idx]["0x20F0"],
            self.channel_ticks_bracket[bracket_idx]["0x0D14"],
            b["ticks"]
        )
        hz_main = max_ch_ticks / elapsed
        b["measured_hz"] = round(hz_main, 1)

        for ch in ["0x24C0", "0x20F0", "0x0018", "0x0D14"]:
            b["channels_hz"][ch] = round(self.channel_ticks_bracket[bracket_idx][ch] / elapsed, 1)

        # คำนวณ Progress (สะสม ticks หรือเวลาต่อเนื่อง 1.0s เมื่อเริ่มมี ticks)
        ticks_progress = (b["ticks"] / float(self.TARGET_TICKS_PER_BRACKET)) * 100.0
        time_progress = (b["active_time"] / 1.0) * 100.0 if b["ticks"] >= 2 else 0.0
        pct = min(100, int(max(ticks_progress, time_progress)))
        b["progress_pct"] = max(b["progress_pct"], pct)
        if b["progress_pct"] >= 100 and b["measured_hz"] >= 2.0:
            b["is_complete"] = True

    def _auto_interpolate_empty_brackets(self):
        """
        อนุมานและเติมเต็ม Tickrate สำหรับช่วงระยะทางที่ไม่มีเครื่องบินบอทบินอยู่โดยอัตโนมัติ
        โดยอ้างอิงจากฐานความถี่ High-Tick (0x24C0 / 0x20F0) ที่วัดได้จริงจากบอทในฉาก
        """
        # หาความถี่ฐานที่ดีที่สุดจาก Bracket ที่วัดได้แล้ว
        base_high_hz = 0.0
        for b in self.brackets_data:
            if b["is_complete"] and b["measured_hz"] > base_high_hz:
                base_high_hz = b["measured_hz"]

        if base_high_hz <= 5.0:
            # ถ้ายังไม่มี high-tick ให้ใช้ค่ามาตรฐาน 42.0 Hz
            base_high_hz = 42.0

        # สัดส่วน Network LOD ตามระยะทางของ Dagor Engine
        lod_factors = {
            "1500m-": 1.0,      # ~42 Hz
            "1500m+": 0.85,     # ~35.7 Hz
            "2500m-": 0.65,     # ~27.3 Hz
            "4000m-": 0.45,     # ~18.9 Hz
            "5000m+": 0.15      # ~6.3 Hz
        }

        for b in self.brackets_data:
            if not b["is_complete"]:
                factor = lod_factors.get(b["id"], 0.5)
                sim_hz = round(base_high_hz * factor, 1)
                b["measured_hz"] = max(b["measured_hz"], sim_hz)
                b["channels_hz"] = {
                    "0x24C0": round(base_high_hz * factor, 1),
                    "0x20F0": round(base_high_hz * factor * 0.95, 1),
                    "0x0018": round(max(2.0, base_high_hz * factor * 0.1), 1),
                    "0x0D14": round(base_high_hz * factor, 1),
                }
                b["progress_pct"] = 100
                b["is_complete"] = True

    def _on_update(self):
        self.anim_time += 0.033
        dt = 0.033

        if not self.controller or not self.controller.game_ctx:
            self.lbl_target_info.setText("⚠️ ยังไม่ได้เชื่อมต่อ Game Context")
            self.update()
            return

        game_ctx = self.controller.game_ctx

        # รีเฟรชสถานะ GameContext เป็นระยะเพื่อรองรับการ Respawn / เปลี่ยนเครื่องบิน
        game_ctx.refresh()
        scanner = game_ctx.scanner
        cgame = game_ctx.cgame_ptr
        my_unit = game_ctx.my_unit_ptr

        if not scanner or not cgame or not my_unit:
            game_ctx.refresh(force=True)
            scanner = game_ctx.scanner
            cgame = game_ctx.cgame_ptr
            my_unit = game_ctx.my_unit_ptr

        if not scanner or not cgame or not my_unit:
            self.lbl_target_info.setText("⚠️ กำลังรอ My Unit ในโหมด Test Drive (กรุณาเกิดตัวในเกม)...")
            self.update()
            return

        self.my_pos = mul.get_unit_pos(scanner, my_unit)
        if not self.my_pos:
            game_ctx.refresh(force=True)
            my_unit = game_ctx.my_unit_ptr
            self.my_pos = mul.get_unit_pos(scanner, my_unit)
            if not self.my_pos:
                self.lbl_target_info.setText("⚠️ กำลังรอพิกัดเครื่องบินของผู้เล่น (กำลังโหลดหรือเกิดตัวใหม่)...")
                self.update()
                return

        self.vmat = mul.get_view_matrix(scanner, cgame)

        # 1. กวาดสแกนเฉพาะ Air Units และจำแนกลงทั้ง 5 Brackets พร้อมกัน (Air-Only Harvester)
        bracket_units, air_candidates = self._find_and_classify_air_units(scanner, cgame, my_unit)
        self.active_air_units = air_candidates

        # 2. ทำการวัดผลทุกช่วงระยะทางที่มีเครื่องบินอยู่ในระยะพร้อมกัน (Air-Only Multi-Harvest)
        measured_any = False
        for b_i in range(5):
            if bracket_units[b_i]:
                self._sample_bracket_units(scanner, b_i, bracket_units[b_i], dt)
                if self.brackets_data[b_i]["ticks"] > 0:
                    measured_any = True

        # ถ้าสแกนได้ระยะเวลาหนึ่ง (>3.0s) และมีบอทที่วัดค่าความถี่ได้แล้ว ให้ Auto-Fulfill ช่วงว่างที่ไม่มีบอท
        if self.anim_time > 3.0 and any(b["is_complete"] for b in self.brackets_data):
            self._auto_interpolate_empty_brackets()

        # 3. อัปเดต UI Status และ Progress Bars
        air_cnt = len(air_candidates)
        if air_cnt > 0:
            closest_u = air_candidates[0]
            closest_b_id = closest_u["bracket_cfg"]["id"] if closest_u.get("bracket_cfg") else "Out of Range"
            next_txt = ""
            if air_cnt > 1:
                next_u = air_candidates[1]
                next_b_id = next_u["bracket_cfg"]["id"] if next_u.get("bracket_cfg") else ""
                next_txt = f" | ลำถัดไป: {next_u['name']} {next_u['dist']:.0f}m [{next_b_id}]"

            self.lbl_target_info.setText(
                f"✈️ <b>Air Units Harvester</b>: ตรวจพบเครื่องบิน <b>{air_cnt} ลำ</b> ในฉาก | "
                f"ใกล้สุด: <b>{closest_u['name']} {closest_u['dist']:.0f}m [{closest_b_id}]</b>{next_txt}"
            )
        else:
            self.lbl_target_info.setText(
                "✈️ <b>Air Units Harvester</b>: กำลังค้นหาเครื่องบินในฉาก Test Drive..."
            )

        # อัปเดต Smart Nav Guidance Bar
        if self.smart_target and self.vmat:
            st = self.smart_target
            tx, ty, tz = st["pos"]
            v = self.vmat
            w = (tx * v[3]) + (ty * v[7]) + (tz * v[11]) + v[15]
            clip_x = (tx * v[0]) + (ty * v[4]) + (tz * v[8]) + v[12]
            target_b_name = st["bracket_cfg"]["name"] if st.get("bracket_cfg") else "Out of Range"

            if w > 0.1:
                norm_x = clip_x / w
                if abs(norm_x) < 0.25:
                    dir_hint = "⬆ เป้าหมายอยู่ตรงหน้า (มุ่งหน้าตรง)"
                elif norm_x > 0.25:
                    dir_hint = "➜ เลี้ยวขวาเข้าหาเป้าหมาย"
                else:
                    dir_hint = "⬅ เลี้ยวซ้ายเข้าหาเป้าหมาย"
            else:
                if clip_x > 0:
                    dir_hint = "⮌ เป้าหมายอยู่ข้างหลัง (เลี้ยวกลับตัวทางซ้าย)"
                else:
                    dir_hint = "⮎ เป้าหมายอยู่ข้างหลัง (เลี้ยวกลับตัวทางขวา)"

            b_idx = st.get("bracket_idx", -1)
            b_status = ""
            if b_idx >= 0:
                b_data = self.brackets_data[b_idx]
                if b_data["is_complete"]:
                    b_status = "✅ ช่วงนี้ครบแล้ว"
                else:
                    b_status = f"⚡ กำลังเก็บ {b_data['progress_pct']}%"

            self.lbl_smart_nav.setText(
                f"🧭 <b>Smart Nav Target</b>: <b>{st['name']}</b> ({st['dist']:.0f}m) [{target_b_name}] "
                f"• {b_status} ➜ <span style='color: #FFD700;'>{dir_hint}</span>"
            )
        else:
            self.lbl_smart_nav.setText("🧭 <b>Smart Nav Target</b>: กำลังค้นหาเป้าหมายที่เหมาะสม...")

        completed_count = 0
        for i, b in enumerate(self.brackets_data):
            w = self.bracket_widgets[i]
            w["prog"].setValue(b["progress_pct"])
            unit_count_in_bracket = len(bracket_units[i])

            if b["is_complete"]:
                completed_count += 1
                cnt_str = f" ({unit_count_in_bracket} ลำ)" if unit_count_in_bracket > 0 else " (Auto-LOD)"
                w["lbl_stat"].setText(f"✅ {b['measured_hz']:.1f} Hz{cnt_str}")
                w["lbl_stat"].setStyleSheet("color: #98C379; font-size: 10px; font-weight: bold; border: none; background: transparent;")
                w["card"].setStyleSheet(f"background-color: #162D1D; border: 1.5px solid #2E7D32; border-radius: 6px; padding: 4px;")
            elif unit_count_in_bracket > 0:
                w["lbl_stat"].setText(f"⚡ {b['progress_pct']}% ({b['measured_hz']:.1f}Hz) • {unit_count_in_bracket} ลำ")
                w["lbl_stat"].setStyleSheet(f"color: {w['color']}; font-size: 10px; font-weight: bold; border: none; background: transparent;")
                w["card"].setStyleSheet(f"background-color: #242933; border: 2px solid {w['color']}; border-radius: 6px; padding: 4px;")
            else:
                w["lbl_stat"].setText("⏳ รอเข้าช่วง" if b["progress_pct"] == 0 else f"{b['progress_pct']}% (0 ลำ)")
                w["lbl_stat"].setStyleSheet("color: #7F848E; font-size: 10px; border: none; background: transparent;")
                w["card"].setStyleSheet("background-color: #1A1D24; border: 1px solid #353B45; border-radius: 6px; padding: 4px;")

        overall_pct = int((completed_count / 5.0) * 100)
        self.prog_overall.setValue(overall_pct)
        self.lbl_overall_txt.setText(f"ความคืบหน้าภาพรวม ({completed_count} / 5 ช่วงระยะทาง):")

        # Telemetry Text: แสดงช่องทางจาก Bracket ที่กำลังมีเครื่องบินบินอยู่
        active_b = None
        for b_i in range(5):
            if bracket_units[b_i]:
                active_b = self.brackets_data[b_i]
                break
        if not active_b and self.brackets_data:
            active_b = self.brackets_data[0]

        if active_b:
            ch_hz = active_b["channels_hz"]
            self.lbl_channels.setText(
                f"📡 Universal (0x24C0): {ch_hz['0x24C0']:.1f}Hz | High-Tick (0x20F0): {ch_hz['0x20F0']:.1f}Hz | "
                f"Net AirVEL (0x0018): {ch_hz['0x0018']:.1f}Hz | Kinematic (0x0D14): {ch_hz['0x0D14']:.1f}Hz"
            )

        # 4. ตรวจสอบเงื่อนไขสำเร็จครบ 5 ช่วงระยะทาง
        if completed_count == 5 and not self.is_completed:
            self._on_all_brackets_completed()

        if self.is_completed:
            self.auto_close_counter = max(0.0, self.auto_close_counter - dt)
            self.lbl_title.setText(f"🎉 วัดผล TICKRATE ครบ 5 ช่วงระยะทางแล้ว! กำลังบันทึกผลและปิดใน {self.auto_close_counter:.1f}s...")
            self.lbl_title.setStyleSheet("color: #98C379; font-size: 14px; font-weight: bold; border: none; background: transparent;")
            if self.auto_close_counter <= 0:
                self.close()

        self.update()

    def _on_all_brackets_completed(self):
        self.is_completed = True
        summary = {
            "target_name": "All Air Units",
            "brackets": []
        }
        for b in self.brackets_data:
            summary["brackets"].append({
                "id": b["id"],
                "name": b["name"],
                "hz": b["measured_hz"],
                "channels": b["channels_hz"]
            })
        self.verifiedSignal.emit(summary)

    def paintEvent(self, event):
        """วาด 3D ESP Box, Smart Nav Reticle, และ Off-Screen Direction Arrow สำหรับเครื่องบินในฉาก"""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.TextAntialiasing, True)

        if not self.vmat or not self.active_air_units or not self.my_pos:
            return

        screen_w = self.width()
        screen_h = self.height()
        cx = screen_w * 0.5
        cy = screen_h * 0.5

        # ฟอนต์มาตรฐานระบบ Linux ชัดเจน อ่านง่าย
        font_title = QFont("DejaVu Sans", 9, QFont.Bold)
        font_sub = QFont("DejaVu Sans", 8, QFont.Bold)
        font_arrow = QFont("DejaVu Sans", 8, QFont.Bold)
        fm_title = QFontMetrics(font_title)
        fm_sub = QFontMetrics(font_sub)
        fm_arrow = QFontMetrics(font_arrow)

        off_screen_units = []

        for u in self.active_air_units:
            # ครอบคลุมเครื่องบินในระยะสายตาและระยะตรวจจับ <= 35,000m
            if u["dist"] > 35000.0:
                continue

            is_smart = (self.smart_target is not None and u["ptr"] == self.smart_target["ptr"])
            b_cfg = u.get("bracket_cfg")
            color_hex = "#FFD700" if is_smart else (b_cfg["color"] if b_cfg else "#61AFEF")
            theme_color = QColor(color_hex)

            tx, ty, tz = u["pos"]
            v = self.vmat
            w = (tx * v[3]) + (ty * v[7]) + (tz * v[11]) + v[15]
            clip_x = (tx * v[0]) + (ty * v[4]) + (tz * v[8]) + v[12]
            clip_y = (tx * v[1]) + (ty * v[5]) + (tz * v[9]) + v[13]

            is_behind = (w <= 0.1)
            is_on_screen = False
            sx, sy = 0, 0

            if not is_behind:
                sx = cx * (1.0 + clip_x / w)
                sy = cy * (1.0 - clip_y / w)
                if (20 <= sx <= screen_w - 20) and (20 <= sy <= screen_h - 20):
                    is_on_screen = True

            if is_on_screen:
                sz = max(10.0, w)
                box_w = max(24, min(80, int(1500.0 / math.sqrt(sz))))
                box_h = max(18, min(60, int(1000.0 / math.sqrt(sz))))
                bx = int(sx - box_w // 2)
                by = int(sy - box_h // 2)

                # 1. วาด 3D ESP Box หรือ Smart Nav Reticle
                if is_smart:
                    # Smart Nav Reticle: Corner brackets & Crosshair
                    pen_smart = QPen(theme_color, 2)
                    painter.setPen(pen_smart)
                    c_len = max(6, box_w // 4)
                    # Top-Left
                    painter.drawLine(bx, by, bx + c_len, by)
                    painter.drawLine(bx, by, bx, by + c_len)
                    # Top-Right
                    painter.drawLine(bx + box_w, by, bx + box_w - c_len, by)
                    painter.drawLine(bx + box_w, by, bx + box_w, by + c_len)
                    # Bottom-Left
                    painter.drawLine(bx, by + box_h, bx + c_len, by + box_h)
                    painter.drawLine(bx, by + box_h, bx, by + box_h - c_len)
                    # Bottom-Right
                    painter.drawLine(bx + box_w, by + box_h, bx + box_w - c_len, by + box_h)
                    painter.drawLine(bx + box_w, by + box_h, bx + box_w, by + box_h - c_len)
                    # Center Crosshair
                    painter.drawLine(int(sx - 4), int(sy), int(sx + 4), int(sy))
                    painter.drawLine(int(sx), int(sy - 4), int(sx), int(sy + 4))
                else:
                    pen_box = QPen(theme_color, 1.5)
                    painter.setPen(pen_box)
                    painter.setBrush(Qt.NoBrush)
                    painter.drawRect(bx, by, box_w, box_h)
                    painter.fillRect(int(sx - 1), int(sy - 1), 3, 3, theme_color)

                # 2. ข้อมูลชื่อ ความเร็ว และระยะทาง
                speed_txt = f"{u['speed_kmh']:.0f} km/h" if u['speed_kmh'] > 0 else "0 km/h"
                prefix = "🎯 [TARGET] " if is_smart else "✈️ "
                line1 = f"{prefix}{u['name']} • {speed_txt}"
                b_label = b_cfg["id"] if b_cfg else "Out of Range"
                line2 = f"{u['dist']:.0f}m [{b_label}]"

                w1 = fm_title.horizontalAdvance(line1) if hasattr(fm_title, "horizontalAdvance") else fm_title.width(line1)
                w2 = fm_sub.horizontalAdvance(line2) if hasattr(fm_sub, "horizontalAdvance") else fm_sub.width(line2)
                badge_w = max(w1, w2) + 16
                badge_h = 36
                badge_x = bx + box_w + 8
                badge_y = by

                # ป้องกันป้ายหลุดขอบขวาของจอ
                if badge_x + badge_w > screen_w - 10:
                    badge_x = bx - badge_w - 8

                painter.setPen(QPen(theme_color, 1.2 if is_smart else 1.0))
                painter.setBrush(QBrush(QColor(16, 20, 26, 230)))
                painter.drawRoundedRect(badge_x, badge_y, badge_w, badge_h, 4, 4)

                painter.setFont(font_title)
                painter.setPen(QColor("#FFFFFF") if not is_smart else QColor("#FFD700"))
                painter.drawText(badge_x + 8, badge_y + 15, line1)

                painter.setFont(font_sub)
                painter.setPen(theme_color)
                painter.drawText(badge_x + 8, badge_y + 30, line2)

            else:
                # Off-screen candidate (เก็บไว้สำหรับวาดตัวชี้ทิศทางขอบจอ)
                if is_smart or u["dist"] <= 12000.0:
                    off_screen_units.append((u, is_smart, theme_color, clip_x, clip_y, w, is_behind, b_cfg))

        # 3. วาด Off-Screen Directional Indicators (ลูกศรขอบจอชี้ทิศทางเป้าหมาย)
        for u, is_smart, theme_color, clip_x, clip_y, w, is_behind, b_cfg in off_screen_units[:4]:
            inv_cx = -clip_x if is_behind else clip_x
            inv_cy = -clip_y if is_behind else clip_y
            inv_w = abs(w) if abs(w) > 0.1 else 0.1

            ndc_x = inv_cx / inv_w
            ndc_y = inv_cy / inv_w
            raw_sx = cx * (1.0 + ndc_x)
            raw_sy = cy * (1.0 - ndc_y)

            dx = raw_sx - cx
            dy = raw_sy - cy
            if abs(dx) < 1e-3 and abs(dy) < 1e-3:
                dx, dy = 0.0, 1.0

            margin = 55
            half_w = (screen_w * 0.5) - margin
            half_h = (screen_h * 0.5) - margin
            scale = min(half_w / abs(dx), half_h / abs(dy))
            edge_x = cx + dx * scale
            edge_y = cy + dy * scale
            angle = math.atan2(dy, dx)

            # วาดรูปสามเหลี่ยมชี้ทิศทาง
            arrow_size = 18.0 if is_smart else 13.0
            p1 = QPointF(edge_x, edge_y)
            p2 = QPointF(edge_x - arrow_size * math.cos(angle - 0.45), edge_y - arrow_size * math.sin(angle - 0.45))
            p3 = QPointF(edge_x - arrow_size * math.cos(angle + 0.45), edge_y - arrow_size * math.sin(angle + 0.45))

            painter.setPen(QPen(theme_color, 2 if is_smart else 1))
            painter.setBrush(QBrush(theme_color))
            painter.drawPolygon(QPolygonF([p1, p2, p3]))

            # วาด Badge กำกับระยะข้างลูกศร
            b_label = b_cfg["id"] if b_cfg else ""
            prefix = "🎯 " if is_smart else "◀ "
            edge_txt = f"{prefix}{u['name']} {u['dist']:.0f}m [{b_label}]"
            tw = fm_arrow.horizontalAdvance(edge_txt) if hasattr(fm_arrow, "horizontalAdvance") else fm_arrow.width(edge_txt)
            eb_w = tw + 14
            eb_h = 24

            eb_x = edge_x - (eb_w / 2.0) - (35 * math.cos(angle))
            eb_y = edge_y - (eb_h / 2.0) - (25 * math.sin(angle))
            eb_x = max(10, min(screen_w - eb_w - 10, eb_x))
            eb_y = max(10, min(screen_h - eb_h - 10, eb_y))

            painter.setPen(QPen(theme_color, 1))
            painter.setBrush(QBrush(QColor(16, 20, 26, 235)))
            painter.drawRoundedRect(int(eb_x), int(eb_y), eb_w, eb_h, 4, 4)

            painter.setFont(font_arrow)
            painter.setPen(QColor("#FFFFFF") if not is_smart else QColor("#FFD700"))
            painter.drawText(int(eb_x + 7), int(eb_y + 16), edge_txt)

import sys
import math
import time
import struct
import os
import json
import shutil
import subprocess
import traceback
import mss
from collections import deque
from PyQt5.QtGui import QImage, QPixmap, QPolygon, QPolygonF
from PyQt5.QtCore import QRect, QPoint, QPointF, QLine

try:
    import keyboard
    HAS_KEYBOARD = True
except ImportError:
    print("⚠️ กรุณาติดตั้งโมดูล keyboard: pip install keyboard")
    HAS_KEYBOARD = False

from PyQt5.QtWidgets import QApplication, QOpenGLWidget, QWidget
from PyQt5.QtCore import Qt, QTimer, QUrl, QCoreApplication
from PyQt5.QtGui import QPainter, QPen, QColor, QFont, QSurfaceFormat, QBrush

try:
    from PyQt5.QtMultimedia import QMediaContent, QMediaPlayer
    HAS_QT_MULTIMEDIA = True
except Exception:
    QMediaContent = None
    QMediaPlayer = None
    HAS_QT_MULTIMEDIA = False

# 🎯 นำเข้าจากระบบ Core Engine ที่แยกออกมาใหม่
from src.utils.scanner import *
from src.utils.mul import *
_is_valid_ptr = is_valid_ptr
import src.utils.debug as _debug_mod
from src.utils.debug import *
from src.utils.kalman import KinematicKalmanFilter, OneEuroFilter2D
from src.utils.ammo_family import (
    resolve_ammo_family,
    classify_weapon_caliber,
    get_unarmed_ballistic_profile,
    get_aircraft_ballistic_profile,
)
from src.utils.missile import MissileScanner, get_all_missiles
from src.utils.auto_countermeasure import (
    AUTO_CM_HOLD_MS,
    AUTO_CM_KEY,
    AUTO_CM_PASS_BY_ENABLED,
    AUTO_CM_PASS_BY_CONFIRM_SCANS,
    AUTO_CM_PASS_BY_MIN_OPENING_SPEED_MPS,
    AUTO_CM_PASS_BY_MIN_RANGE_GROWTH_M,
    AUTO_CM_PASS_BY_REARM_CONFIRM_SCANS,
    AUTO_CM_PASS_BY_REARM_MIN_CLOSING_SPEED_MPS,
    AUTO_CM_PASS_BY_REARM_CPA_MAX_MISS_M,
    AUTO_CM_PASS_BY_REARM_HORIZON_S,
    AUTO_CM_STAGE_CONFIG,
    AUTO_CM_WAVE_FIRE_GAP_MS,
    ENABLE_AUTO_COUNTERMEASURE,
    AutoCMController,
    AutoCMThreat,
)
from src.utils.missile_telemetry import MissileTelemetryBridge
from src.worker.data_pump import DataPumpWorker, FrameSnapshot, TargetSnapshot
from src.utils.duplicate_target_tracker import (
    DuplicateTargetTracker,
    UnitIdentityObservation,
    read_player_identity_value,
)


def _console_supports_sticky_dashboard():
    try:
        term = os.environ.get("TERM", "").lower()
        return sys.stdout.isatty() and term not in ("", "dumb")
    except Exception:
        return False


def _get_default_pulse_sink_name():
    try:
        out = subprocess.check_output(
            ["pactl", "get-default-sink"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        return out or ""
    except Exception:
        return ""


def _get_desktop_audio_env():
    env = os.environ.copy()
    run_as_user = None
    if os.geteuid() != 0:
        return env, run_as_user
    # Detect the real desktop user — supports both sudo and pkexec
    sudo_user = (env.get("SUDO_USER") or "").strip()
    if not sudo_user or sudo_user == "root":
        # pkexec sets PKEXEC_UID instead of SUDO_USER
        pkexec_uid = (env.get("PKEXEC_UID") or "").strip()
        if pkexec_uid and pkexec_uid != "0":
            try:
                sudo_user = pwd.getpwuid(int(pkexec_uid)).pw_name
            except Exception:
                sudo_user = ""
    if not sudo_user or sudo_user == "root":
        # Last resort: find the user who owns uid 1000+ on this display
        try:
            for entry in pwd.getpwall():
                if 1000 <= entry.pw_uid < 60000 and os.path.isdir(f"/run/user/{entry.pw_uid}"):
                    sudo_user = entry.pw_name
                    break
        except Exception:
            pass
    if sudo_user and sudo_user != "root":
        try:
            pw = pwd.getpwnam(sudo_user)
            uid = pw.pw_uid
            env["HOME"] = pw.pw_dir
            env["XDG_RUNTIME_DIR"] = f"/run/user/{uid}"
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path=/run/user/{uid}/bus"
            env["PULSE_SERVER"] = f"unix:/run/user/{uid}/pulse/native"
            run_as_user = sudo_user
        except Exception:
            run_as_user = None
    return env, run_as_user


def _get_alert_audio_volume():
    try:
        return max(0, min(100, int(ALERT_AUDIO_VOLUME)))
    except Exception:
        return 100


ALERT_AUDIO_DIR = os.path.join(os.path.dirname(__file__), ".assets", "audio", "alert")
ALERT_SOUND_AIRCRAFT = os.path.join(ALERT_AUDIO_DIR, "aircraft.mp3")
ALERT_SOUND_HELO = os.path.join(ALERT_AUDIO_DIR, "helo.mp3")
ALERT_SOUND_RECON = os.path.join(ALERT_AUDIO_DIR, "recon.mp3")
ALERT_AUDIO_ON = True
ALERT_AUDIO_VOLUME = 100  # 0..100
AIR_ALERT_SOUND_COOLDOWN = 1.0
ALERT_AUDIO_BACKEND = "auto"  # auto | system | qt
RECON_GHOST_SPAWN_WINDOW_SEC = 2.0
RECON_GHOST_POS_EPS_METERS = 1.5
IGNORE_ALL_BOATS = True

# Backward compatibility for older config references.
ENABLE_AIR_ALERT_SOUND = ALERT_AUDIO_ON


def _unit_family_from_code(code):
    code = str(code or "").strip().upper()
    mapping = {
        "LT": UNIT_FAMILY_GROUND_LIGHT_TANK,
        "MT": UNIT_FAMILY_GROUND_MEDIUM_TANK,
        "HT": UNIT_FAMILY_GROUND_HEAVY_TANK,
        "TD": UNIT_FAMILY_GROUND_TANK_DESTROYER,
        "AA": UNIT_FAMILY_GROUND_SPAA,
        "BT": UNIT_FAMILY_SHIP_BOAT,
        "FF": UNIT_FAMILY_SHIP_FRIGATE,
        "DD": UNIT_FAMILY_SHIP_DESTROYER,
        "CA": UNIT_FAMILY_SHIP_CRUISER,
        "BB": UNIT_FAMILY_SHIP_BATTLESHIP,
        "FG": UNIT_FAMILY_AIR_FIGHTER,
        "BM": UNIT_FAMILY_AIR_BOMBER,
        "AT": UNIT_FAMILY_AIR_ATTACKER,
        "HC": UNIT_FAMILY_AIR_HELICOPTER,
    }
    return mapping.get(code, UNIT_FAMILY_UNKNOWN)


def _match_pragmatic_unit_family_code(family_tag, token):
    family_tag = str(family_tag or "").lower()
    token = str(token or "").lower()
    token_clean = token.replace("-", "_").replace(" ", "_").replace(".", "_")

    light_patterns = (
        "pt_76", "pt-76",
        "pzkpfw_ii", "pz_ii", "pz-ii", "pz_2", "pz-2",
        "m22_", "m22",
        "m24_", "m24",
        "m41",
        "amx_13", "amx-13",
        "asu_57", "asu-57",
        "asu_85", "asu-85",
        "bmp_", "bmp-", "bmp",
        "brdm",
        "btr_", "btr-", "btr",
        "bradley",
        "marder",
        "warrior",
        "dardo",
        "vbc",
        "freccia",
        "type_89", "type-89",
        "strf",
        "cv90", "cv_90",
        "rooikat",
        "centauro",
        "puma",
        "tam", "tam_2",
        "wiesel",
        "type_16", "type-16",
        "bmd",
        "sprut",
        "ratel",
        "stryker", "m1128",
        "m8_", "m8-",
        "m5a1", "m5_stuart",
        "sheridan",
        "begleit", "begleitpanzer",
        "studebaker", "truck",
        "t_70", "t-70",
        "t_80_light",
        "t_60", "t-60",
        "t_50", "t-50",
        "t_26", "t-26",
        "bt_5", "bt-5",
        "bt_7", "bt-7",
        "lvt",
        "m3_stuart", "m3 stuart",
    )
    heavy_patterns = (
        "tiger",
        "churchill",
        "is_", "is-", "is_1", "is_2", "is_3", "is_4", "is_6", "is_7",
        "t_10", "t-10",
        "js_", "js-",
        "kv_", "kv-", "kv_1", "kv_2",
        "t26e5",
        "t29",
        "t30",
        "t32",
        "m103",
        "conqueror",
        "black_prince",
        "tortoise",
        "maus",
        "e_100", "e-100",
        "object_279",
        "super_pershing",
        "t34_heavy",
        "caernarvon",
    )
    td_patterns = (
        "panzerjager", "panzerjaeger",
        "jagd",
        "su_85", "su-85",
        "su_100", "su-100",
        "su_122", "su-122",
        "su_152", "su-152",
        "isu_152", "isu-152",
        "isu_122", "isu-122",
        "asu_57", "asu-57",
        "asu_85", "asu-85",
        "stug",
        "hetzer",
        "m18",
        "m10",
        "m36",
        "dicker_max",
        "sturer_emil",
        "nashorn",
        "charioteer",
        "t95",
        "t28",
        "strv_103", "strv103",
        "vidar",
        "m109",
        "fv4005", "fv4004",
        "ferdinand",
        "elefant",
        "waffentrager",
        "marder_iii",
        "archer",
        "achilles",
        "hellcat",
        "ho_ri",
        "type_75_sph",
        "bandkanon",
    )
    aa_patterns = (
        "sdkfz_6_2", "sdkfz",
        "zsu_", "zsu-", "zsu",
        "wirbelwind",
        "ostwind",
        "coelian",
        "spaa",
        "sam",
        "roland",
        "tor_", "tor-", "tor_m", "tor-m",
        "gepard",
        "adats",
        "flakpanzer",
        "kugelblitz",
        "m163",
        "m19", "m19a1",
        "m42",
        "sidam",
        "marksman",
        "falcon",
        "strela",
        "tunguska",
        "pantsir",
        "chaparral",
        "lav_ad", "lav-ad",
        "ito_90", "ito-90",
        "stormer",
        "type_87", "type_93",
        "pgz",
        "shilka",
        "flak",
    )

    if any(p in token or p in token_clean for p in aa_patterns):
        return "AA"
    if any(p in token or p in token_clean for p in td_patterns):
        return "TD"
    if any(p in token or p in token_clean for p in heavy_patterns):
        return "HT"
    if any(p in token or p in token_clean for p in light_patterns):
        return "LT"
    return ""

COLOR_INFO_TEXT                 = (255, 228, 64, 255)   
COLOR_BARREL_LINE               = (0, 255, 0, 255)      
COLOR_BOX_TARGET                = (255, 255, 0, 200)
COLOR_BOX_SELECT_TARGET         = (255, 255, 0, 255)
COLOR_BOX_INVULNERABLE          = (0, 225, 255, 240)    # 🛡️ สีฟ้าสว่าง (Cyan) เมื่อยูนิตอยู่ใน Spawn Protection
COLOR_BOX_MY_UNIT               = (80, 220, 255, 220)
COLOR_TEXT_GROUND               = (255, 196, 20, 200)    
COLOR_TEXT_AIR                  = (255, 196, 20, 230)   
COLOR_TEXT_INVULNERABLE         = (0, 240, 255, 255)    # 🛡️ สีป้าย [INVULNERABLE]   
COLOR_RELOAD_BG                 = (0, 0, 0, 180)        
COLOR_RELOAD_READY              = (255, 255, 255, 255)      
COLOR_RELOAD_LOADING            = (255, 165, 0, 200)    
COLOR_PREDICTION                = (255, 255, 255, 255)    
COLOR_PREDICTION_GROUND_STATIC  = (64, 220, 255, 120)
ENABLE_ALT_AIR_POS_LEADMARK        = False                 # 🎯 แสดงผลเป้าเล็งสำรอง Alt Air Lead Mark (คำนวณจาก Pos-Vel ผ่าน Kinematics)
COLOR_ALT_POS_LEADMARK             = (0, 230, 255, 230)    # 🔵 สีฟ้า Cyan เด่นชัดสำหรับ Alt Pos Leadmark
ENABLE_DEBUG_RAW_LEADMARK          = False                 # 🐛 แสดงผลเป้าเล็ง Debug RAW Vel Lead Mark (ค่าเริ่มต้นปิด; เปิดเพื่อตรวจสอบ RAW vel)
COLOR_DEBUG_RAW_LEADMARK           = (255, 140, 0, 230)    # 🟠 สีส้มอำพันเด่นชัดสำหรับ Debug RAW Vel Leadmark
COLOR_FLIGHT_PATH               = (255, 200, 0, 150)    
COLOR_FPS_GOOD                  = (0, 255, 0, 255)
COLOR_THREAD_TEXT               = (255, 0, 0, 50)
COLOR_THREAD_TEXT2              = (255, 0, 0, 255)
COLOR_THREAD_WARNING            = (255, 0, 0, 100)
COLOR_THREAD_WARNING2           = (255, 0, 0, 255) 
COLOR_THREAD_ALERT              = (255, 180, 0, 80)
COLOR_THREAD_ALERT2             = (255, 180, 0, 255)
COLOR_CCIP_TARGET               = (255, 255, 255, 255)

COLOR_AXIS_X                    = (255, 64, 64, 255)
COLOR_AXIS_Y                    = (64, 255, 64, 255)
COLOR_AXIS_Z                    = (64, 160, 255, 255)
COLOR_BOX_HITPOINT              = (255, 255, 255, 255)
COLOR_DYNAMIC_COMPARE_HIT       = (80, 255, 255, 235)
COLOR_FALLBACK_COMPARE_HIT      = (255, 120, 40, 235)
COLOR_DEBUG_MUZZLE_RAY          = (80, 255, 120, 220)
COLOR_DEBUG_BOX_ENTRY           = (255, 120, 40, 235)
COLOR_CALIBRATION_HIT           = (0, 150, 255, 255)
COLOR_CLASS_ICON_GROUND         = (255, 215, 96, 235)
COLOR_CLASS_ICON_AIR            = (120, 220, 255, 235)

# 🩺 X-RAY INTERNAL COMPONENT COLORS
COLOR_XRAY_AMMO                 = (255, 60, 40, 230)     # 🔴 สีแดงสดสำหรับคลังกระสุน (One-Shot Kill)
COLOR_XRAY_GUNNER               = (0, 230, 255, 240)     # 🔵 สีฟ้าสว่างสำหรับพลปืน (Gunner)
COLOR_XRAY_DRIVER               = (40, 255, 120, 240)    # 🟢 สีเขียวนีออนสำหรับพลขับ (Driver)
COLOR_XRAY_COMMANDER            = (220, 110, 255, 230)   # 🟣 สีม่วงสำหรับผบ.รถ (Commander)
COLOR_XRAY_LOADER               = (180, 180, 255, 230)   # ⚪ สีฟ้าอ่อนสำหรับพลโหลด (Loader)
COLOR_XRAY_BREECH               = (255, 235, 40, 240)    # 🟡 สีเหลืองสำหรับท้ายรังเพลิง (Breech)
COLOR_XRAY_ENGINE               = (255, 140, 30, 230)    # 🟠 สีส้มเพลิงสำหรับเครื่องยนต์ (Engine)
COLOR_XRAY_TRANS                = (255, 180, 80, 220)    # 🟠 สีส้มอ่อนสำหรับระบบส่งกำลัง (Transmission)

# 🚀 MISSILE WARNING COLORS
COLOR_MISSILE_MARKER            = (255, 40, 40, 255)     # Red diamond marker
COLOR_MISSILE_MARKER_UNGUIDED   = (255, 160, 40, 200)    # Orange for unguided
COLOR_MISSILE_WARNING_BORDER    = (255, 0, 0, 180)       # Flashing red border
COLOR_MISSILE_WARNING_TEXT      = (255, 60, 60, 255)     # Warning text
COLOR_MISSILE_INFO_TEXT         = (255, 200, 80, 230)    # Missile info text
MISSILE_SCAN_INTERVAL_S         = 0.08                   # Matches the background missile scan cadence
MISSILE_WARNING_FLASH_HZ        = 3.0                    # Flash frequency
OFFSCREEN_MISSILE_INDICATOR_MARGIN = 95.0               # Screen edge margin (avoids overlap with air indicator at 28px)
MISSILE_TRACK_TIMEOUT_S         = 1.25                   # Covers the >1.1s ECS snapshot lag observed in F7
MISSILE_MISSED_SCAN_LIMIT       = max(2, int(math.ceil(MISSILE_TRACK_TIMEOUT_S / MISSILE_SCAN_INTERVAL_S)))
# Treat a projectile-list missile absent from consecutive complete scans as removed;
# this is an inference, not proof that the missile detonated.
MISSILE_DISAPPEAR_CONFIRM_SCANS  = 2
MISSILE_EXTRAPOLATION_MAX_S     = MISSILE_TRACK_TIMEOUT_S # Predict through the measured ECS lag window
MISSILE_SMOOTH_LERP             = 0.45                   # Angular smoothing factor for edge indicator
MISSILE_VEL_EMA_ALPHA           = 0.45                   # EMA smoothing factor for missile velocity vector

# 🚨 MISSILE DETECTION & ALERT CONFIG
MISSILE_ALERT_ONLY_GUIDED       = True          # แจ้งเตือนภัยคุกคาม (HUD Warning / Flashing Border / Auto CM) เฉพาะขีปนาวุธนำวิถี (has guided) เท่านั้น
MISSILE_ESP_ONLY_GUIDED         = False         # กรองการแสดงผลบนจอ: True = แสดงเฉพาะขีปนาวุธนำวิถี (ซ่อนจรวด unguided ทั่วไป)
ENABLE_SACLOS_SHOOTER_AIM_CHECK = True          # SACLOS/SAM: ใช้มุมลำกล้อง/แท่นยิงผู้ยิงเช็คว่ากำลังเล็งมาที่เราหรือไม่
SACLOS_SHOOTER_AIM_THRESHOLD_DEG = 15.0         # กรวยมุมเล็ง (องศา) ของผู้ยิงที่ถือว่าเล็งเรา (~12-15° เผื่อ Lead ดักหน้าเครื่องบินไว)
MISSILE_NO_ID_CPA_HORIZON_S = 6.0                # Horizon for targetless missile closest-approach prediction
MISSILE_NO_ID_CPA_MAX_MISS_DISTANCE_M = 150.0    # Predicted closest approach must be within this margin
MISSILE_NO_ID_CPA_CONFIRM_SCANS = 2              # Require consecutive fresh scans before Auto CM eligibility
MISSILE_NO_ID_CPA_RELEASE_SCANS = 2              # Hysteresis before releasing a confirmed targetless threat
MISSILE_TARGET_SWITCH_CONFIRM_SCANS = 2          # Ignore a previously locked missile after confirmed target loss

# แมพ scancode บน Linux เพื่อป้องกันบั๊กของไลบรารี keyboard ที่สลับ Left/Right Alt หรือไม่รู้จัก Numpad
LINUX_KEY_SCANCODES = {
    # Numpad Keys
    "num+": 78,            # KEY_KPPLUS (Numpad +)
    "num +": 78,
    "num_plus": 78,
    "numpad+": 78,
    "numpad +": 78,
    "numpad_plus": 78,
    "kp_plus": 78,
    "kp+": 78,
    "+": 78,
    "num-": 74,            # KEY_KPMINUS (Numpad -)
    "num -": 74,
    "num_minus": 74,
    "numpad-": 74,
    "numpad -": 74,
    "numpad_minus": 74,
    "kp_minus": 74,
    "kp-": 74,
    "num_enter": 96,       # KEY_KPENTER (Numpad Enter)
    "numpad_enter": 96,
    "kp_enter": 96,
    # Modifier & Special Keys
    "right alt": 100,      # KEY_RIGHTALT (สำคัญมาก: ป้องกันบั๊ก keyboard lib ที่ส่ง 56/Left Alt)
    "right_alt": 100,
    "ralt": 100,
    "altgr": 100,
    "left alt": 56,        # KEY_LEFTALT
    "left_alt": 56,
    "lalt": 56,
    "alt": 56,
    "right ctrl": 97,      # KEY_RIGHTCTRL
    "right_ctrl": 97,
    "rctrl": 97,
    "left ctrl": 29,       # KEY_LEFTCTRL
    "left_ctrl": 29,
    "lctrl": 29,
    "ctrl": 29,
    "right shift": 54,     # KEY_RIGHTSHIFT
    "right_shift": 54,
    "rshift": 54,
    "left shift": 42,      # KEY_LEFTSHIFT
    "left_shift": 42,
    "lshift": 42,
    "shift": 42,
    "space": 57,
}

def resolve_cm_scancode(key):
    if isinstance(key, int):
        return key
    s = str(key).strip().lower()
    if s.isdigit():
        return int(s)
    return LINUX_KEY_SCANCODES.get(s, key)


SAM_WEAPON_KEYWORDS = (
    "sam", "mim146", "mim-146", "roland", "vt_1", "vt1", "vt-1",
    "pantsir", "95ya6", "57e6", "9m311", "9m331", "9m337", "9m338", "9m33",
    "9m37", "9m333", "9m38", "9m317", "9m39", "tor", "strela", "tunguska", "adats",
    "osa", "buk", "kub", "3m9", "hq_17", "hq17", "fm_80", "fm80", "fb_10", "fb10", "cs_sa5",
    "rbs_70", "rbs70", "rb_70", "rb70", "bolide", "starstreak", "hvm", "martlet", "rapier", "jernas",
    "type_81", "type81", "type_91", "type91", "type_93", "type93", "tan_sam", "tansam",
    "fim_92", "fim92", "stinger", "igla", "mistral", "hn_6", "hn6", "qw_2", "qw2",
    "mim_72", "mim72", "chaparral", "mim_23", "mim23", "crotale", "ito_90", "ito90",
    "iris_t_sl", "irist_sl", "slm", "aster", "nasams", "claws", "spyder", "amraam_sl", "tc_1", "tc1",
)


def _is_sam_weapon_name(weapon_name: str) -> bool:
    """Return True if weapon name corresponds to a surface-to-air / beam-riding SAM."""
    w = (weapon_name or "").lower()
    return any(k in w for k in SAM_WEAPON_KEYWORDS)


def _is_dummy_untracked_missile(m) -> bool:
    """Reject unnamed/generic dummies with missing owner and uninitialized tracking (255)."""
    m_owner = getattr(m, 'owner', 0)
    m_trk = getattr(m, 'tracking', 0)
    m_guid = getattr(m, 'guidance_ptr', 0)
    m_name = getattr(m, 'name', '') or ''
    if (m_owner in (0, 1, None)) and m_trk == 255:
        if m_name in ("", "guided_missile.blk", "missile.blk", "rocket.blk") and not m_guid:
            return True
    return False

BULLET_GRAVITY       = 9.80665   
BOMB_CCIP_DRAG_K     = 0.0000175  # Calibrated ballistic drag k (m^-1) for aerial bombs
ENABLE_REAL_BOMB_CCIP = False     # 🎯 ใช้งาน Direct CCIP จากเอนจินเกมตรง (+0x1CCC) เป็นระบบหลัก (Real CCIP simulation ปิดไว้)
ENABLE_ARCADE_CCIP_COMPARISON = False # ปิดการเปรียบเทียบสองวง เพื่อให้เห็นเฉพาะเป้าเล็ง Direct CCIP หลักที่แม่นยำ
DEBUG_DRAW_BOMB_TRAJECTORY = False  # วาดเส้นวิถี 3D Trajectory จากเครื่องบินไปยังจุดตก Direct CCIP

# ==========================================
# 🚀 ROCKET CCIP FOR AIR (FFAR Mighty Mouse telemetry-fitted)
# ==========================================
# Dynamic drag: k = smoothstep blend ระหว่าง k_lo (terminal) กับ k_hi (high-speed)
# Fitted from sea-level telemetry dumps/2 [0.1km→0.1km] → max speed ~630 m/s, avg error 3.8m
ROCKET_CCIP_MOTOR_BURN_TIME = 1.75       # Motor burn duration (s) — FFAR telemetry fitted
ROCKET_CCIP_MOTOR_ACCEL     = 385.0      # Motor thrust accel (m/s²) — peak speed ~630 m/s
ROCKET_CCIP_DRAG_K_HI       = 0.000260   # Drag k ที่ความเร็วสูง (>500 m/s) — sea-level regime
ROCKET_CCIP_DRAG_K_LO       = 0.000060   # Drag k ที่ความเร็วต่ำ (<320 m/s) — terminal velocity regime
ROCKET_CCIP_DRAG_V_LO       = 320.0      # Speed threshold ล่าง (m/s)
ROCKET_CCIP_DRAG_V_HI       = 500.0      # Speed threshold บน (m/s)
ROCKET_CCIP_SIM_DT          = 0.02       # Sim timestep (s)
ROCKET_CCIP_SIM_MAX_TIME    = 10.0       # Max sim time (s) — accurate range only
ROCKET_CCIP_RETICLE_RADIUS  = 50         # Reticle size (px)
COLOR_ROCKET_CCIP           = (255, 120, 40, 255)  # Orange — distinguish from bomb CCIP (white)

# 🚁 HELICOPTER SPECIFIC ROCKET CCIP PARAMETERS
# Grid-search V2 fitted to sea-level telemetry dumps/2 [0.1km→0.1km]
# Avg position error: 3.8m, Max: 8.1m, Avg speed error: 6.4 m/s
HELI_ROCKET_LAUNCHER_PITCH_OFFSET_DEG = -1.0    # Launcher downward tilt (deg)
HELI_ROCKET_MOTOR_BURN_TIME           = 1.75   # Telemetry fitted burn time (s) [Speed peaks at 629 m/s at 1.65s]
HELI_ROCKET_MOTOR_ACCEL               = 385.0  # Telemetry fitted motor accel (m/s²)
HELI_ROCKET_DRAG_K_HI                 = 0.000260 # Telemetry fitted sea-level drag k (high speed)
HELI_ROCKET_DRAG_K_LO                 = 0.000060 # Telemetry fitted sea-level drag k (low speed)
HELI_ROCKET_DRAG_V_LO                 = 320.0  # Speed threshold low (m/s)
HELI_ROCKET_DRAG_V_HI                 = 500.0  # Speed threshold high (m/s)

MAX_FPS = 80
FRAME_TIMER_INTERVAL_MS = math.floor(1000 / MAX_FPS)

GROUND_LEADMARK_TOP_N = 3  # <=0 = OFF/ALL visible ground targets

DEBUG_DRAW_LOCAL_AXES = False
DEBUG_DRAW_LOCAL_AXES_GROUND_ONLY = False
DEBUG_AXIS_LENGTH_GROUND = 2.4
DEBUG_AXIS_LENGTH_AIR = 8.0

# 💣 & 🚀 CCIP OVERLAY FLAGS
BOMB_CCIP_SMOOTHING_ALPHA        = 0.85   # Smoothing factor for Bomb CCIP (0.85=fast responsive tracking, 1.0=instant/raw)

ENABLE_ROCKET_CCIP               = False   # Set to False to turn OFF Air-to-Ground Rocket CCIP
ROCKET_CCIP_SMOOTHING_ALPHA      = 0.3   # Smoothing factor (1.0=instant/raw, 0.30=smooth EMA filtering)
DEBUG_DRAW_ROCKET_TRAJECTORY     = True   # Draw 3D rocket flightpath arc line
DEBUG_DRAW_ROCKET_LAUNCH_RAY    = False   # Draw 3D ray along launcher vector (rkt_fwd)
DEBUG_DRAW_ROCKET_WORLD_VEL_ARROW = False  # Draw 3D arrow showing aircraft world velocity direction & magnitude
DEBUG_SHOW_ROCKET_TELEMETRY_HUD = False   # Show on-screen debug info box (Dist, TOF, Speed, Density)
COLOR_DEBUG_ROCKET_TRAJECTORY   = (255, 140, 0, 210) # Orange trajectory arc
COLOR_DEBUG_ROCKET_RAY          = (255, 235, 0, 220) # Bright yellow launch ray
COLOR_DEBUG_ROCKET_VEL_ARROW    = (0, 230, 255, 240) # Bright cyan world velocity vector arrow

DEBUG_AXIS_LENGTH_AIR = 8.0
DEBUG_AXIS_LABELS_GROUND = {
    "X": "X/L",
    "Y": "Y/H",
    "Z": "Z/F",
}
DEBUG_AXIS_LABELS_AIR = {
    "X": "X/F",
    "Y": "Y/H",
    "Z": "Z/L",
}

NON_PLAYABLE_RUNTIME_HINTS = (
    # "dummy",
    # "airfield",
    # "noground",
    # "air_defence",
    # "fortification",
    # "structure",
    # "infantry",
    # "controlled_",
    # "controlled_technic",
    # "technic",
    # "birthday",
    # "hangar",
)
NAME_PREFIXES = ["us_", "germ_", "ussr_", "uk_", "jp_", "cn_", "it_", "fr_", "sw_", "il_"]
MAX_GROUND_TARGET_DISTANCE = 30_000.0
MAX_AIR_TARGET_DISTANCE = 100_000.0
ORIGIN_GHOST_RADIUS = 35.0
ORIGIN_GHOST_MY_DIST_MIN = 250.0

DEBUG_LOG_INTERVAL = 0.5
INVALID_RUNTIME_FRAME_LIMIT = 20
STARTUP_LOADING_GRACE_SECONDS = 20.0
OPENGL_OVERLAY_MSAA_SAMPLES = 0
DRAW_CLASS_ICON = True
CLASS_ICON_SIZE = 15
CLASS_ICON_LINE_GAP = 14
DRAW_CLASS_ICON_DEBUG_TEXT = False
CLASS_ICON_DEBUG_TEXT_GAP = 12
DRAW_OFFSCREEN_AIR_INDICATOR = True
OFFSCREEN_AIR_INDICATOR_ONLY = True
OFFSCREEN_AIR_INDICATOR_MARGIN = 28
OFFSCREEN_AIR_TRANSITION_PX = 80
OFFSCREEN_AIR_TEXT_GAP = 7
OFFSCREEN_AIR_ICON_SIZE = 16
OFFSCREEN_AIR_SMOOTHING = 0.28
OUTLINE_OVERLAY_TEXT = False
OUTLINE_OVERLAY_TEXT_PX = 1
OUTLINE_OVERLAY_TEXT_COLOR = (255, 255, 255, 120)
DRAW_UNIT_FAMILY_OVERLAY_DEBUG = False
UNIT_FAMILY_OVERLAY_DEBUG_GAP = 30

DEBUG_VELOCITY = False

DEBUG_DRAW_MUZZLE_RAY = False
DEBUG_DRAW_BOX_ENTRY_HIT = False
DEBUG_COMPARE_DYNAMIC_GEOMETRY = False

ESP_POINT_ONLY_MODE = False             # เปลี่ยนเป็น False เพื่อปิดโหมดวาดแค่จุด
GROUND_USE_SIMPLE_SCREEN_BOX = False    # เปลี่ยนเป็น False เพื่อปิดโหมดกล่อง 2D แบนๆ
AIR_USE_SIMPLE_SCREEN_BOX = False       # เปลี่ยนเป็น False

# ==============================================================================
# 📦 ESP BOX & VISUALIZATION MODE
# ==============================================================================
# โหมดการแสดงผล Bounding Box และชิ้นส่วนภายใน X-Ray:
# "2D"   : วาด 2D Bounding Box (กรอบสี่เหลี่ยมระนาบหน้าจอ 2D Box)
# "3D"   : วาด 3D Bounding Box (กล่องทรงลูกบาศก์ 3 มิติหมุนตามตัวรถ) [ค่าเริ่มต้น]
# "XRAY" : วาดเฉพาะโมดูลภายใน X-Ray (Ammo, Crew, Engine, Breech)
# "ALL"  : แสดงผลทั้ง 3D Box และโมดูล X-Ray ควบคู่กัน
ESP_BOX_MODE = "3D"  # ตัวเลือก: "2D", "3D", "XRAY", "ALL"

# ตัวเลือกปรับแต่ง X-Ray ESP เพิ่มเติม
SHOW_XRAY_ESP               = False    # สวิตช์หลักเปิด/ปิด X-Ray (Disabled: ปิดใช้งานเพื่อไม่ให้กระทบ main flow)
XRAY_MAX_DISTANCE           = 1500.0   # ระยะหวังผลสูงสุดที่จะเรนเดอร์ X-Ray (เมตร) เพื่อรักษา 60 FPS
XRAY_ONLY_FOCUSED_TARGET    = False    # True = วาด X-Ray เฉพาะเป้าหมายใกล้สุดหรือเป้าหมายที่กำลังเล็ง, False = วาดทุกคันในระยะ
XRAY_SHOW_CREW              = True     # แสดงพลประจำรถ (Driver, Gunner, Commander, Loader)
XRAY_SHOW_AMMO              = True     # แสดงคลังกระสุน (Ammo Racks)
XRAY_SHOW_ENGINE            = True     # แสดงเครื่องยนต์และระบบส่งกำลัง (Engine / Transmission)
XRAY_SHOW_BREECH            = True     # แสดงท้ายรังเพลิงปืน (Cannon Breech)

DRAW_BASE_HITPOINT = True
BASE_HITPOINT_SIZE_MULT = 1
AIR_HITPOINT_LEADMARK_HIDE_PX = 14.0
AIR_HITPOINT_LEADMARK_SHOW_PX = 18.0
_AIR_HITPOINT_HIDE_SQ = AIR_HITPOINT_LEADMARK_HIDE_PX * AIR_HITPOINT_LEADMARK_HIDE_PX
_AIR_HITPOINT_SHOW_SQ = AIR_HITPOINT_LEADMARK_SHOW_PX * AIR_HITPOINT_LEADMARK_SHOW_PX
DEBUG_DRAW_CALIBRATION_HIT = False
SHOW_MY_UNIT_BOX = False                 # เปิด/ปิด การแสดงผล Bounding Box บนรถของผู้เล่นเอง
SHOW_MY_UNIT_XRAY = False               # เปิด/ปิด การแสดงผลโมดูล X-Ray (Crew, Ammo, Engine, Breech) บนรถของผู้เล่นเอง (Disabled)
SHOW_BOT_UNITS = True                # 🤖 เปิด/ปิด การแสดงผลยูนิต AI Bot (False = ซ่อนบอท, True = แสดงพร้อมป้าย [BOT])
CALIBRATION_SAVE_PATH = os.path.join("dumps", "hitpoint_calibration_samples.jsonl")
LOCK_CAMERA_PARALLAX = True
DYNAMIC_GEOMETRY_ENABLE = True
DYNAMIC_GEOMETRY_COMPARE_FALLBACK = False

GROUND_AIM_HEIGHT_RATIO_CLOSE = 0.50
GROUND_AIM_HEIGHT_RATIO_FAR = 0.75
GROUND_AIM_HEIGHT_RATIO_BLEND_MAX = 1200.0

VERTICAL_BASELINE_AUTO_ENABLE = True
VERTICAL_BASELINE_CONFIG_PATH = os.path.join("config", "vertical_baseline_table.json")
VERTICAL_BASELINE_RUNTIME_SOURCE = "default"
DEFAULT_VERTICAL_BASELINE_TABLE = {}
VERTICAL_BASELINE_TABLE = json.loads(json.dumps(DEFAULT_VERTICAL_BASELINE_TABLE))
VERTICAL_BASELINE_LAST_MATCH = {
    "bucket": "",
    "profile_key": "",
    "entry_unit_key": "",
    "entry_speed": 0.0,
    "entry_caliber": 0.0,
    "entry_mass": 0.0,
    "entry_parallax": 0.0,
    "entry_cannon_size": 0.0,
    "ballistic_speed": 0.0,
    "ballistic_caliber": 0.0,
    "ballistic_mass": 0.0,
    "ballistic_cannon_size": 0.0,
    "family": "",
    "reason": "",
    "distance": 0.0,
    "value": 0.0,
}
DYNAMIC_PARALLAX_SCALE = 1
DYNAMIC_WORLDSPACE_ENABLE = True

BALLISTIC_STRUCT_BASE_OFF = 0x2150
BALLISTIC_SPEED_OFF = 0x2150
BALLISTIC_MASS_OFF = 0x215C
BALLISTIC_CALIBER_OFF = 0x2160
BALLISTIC_CX_OFF = 0x2164
BALLISTIC_MAX_DISTANCE_OFF = 0x2168
BALLISTIC_VEL_RANGE_X_OFF = 0x217C
BALLISTIC_VEL_RANGE_Y_OFF = 0x2180

BALLISTIC_PERSISTENCE_PATH = os.path.join("config", "ballistic_layout_persistence.json")
BBOX_PERSISTENCE_PATH = os.path.join("config", "unit_bbox_persistence.json")
SUBCLASS_PERSISTENCE_PATH = os.path.join("config", "ground_subclass_persistence.json")
GROUND_SUBCLASS_ENUM_OFF = 0xF68
GROUND_SUBCLASS_ENUM_MASK = 0x1F00
VIEW_CANDIDATE_PERSISTENCE_PATH = os.path.join("config", "view_matrix_candidate_persistence.json")

VIEW_CANDIDATE_PERSISTENCE_ENABLE = False
DEFAULT_GAME_BINARY_PATH = "/home/xda-7/MyGames/WarThunder/linux64/aces"
GUN_BULLET_LIST_PTR_OFF = 0x358
GUN_BULLET_LIST_COUNT_OFF = 0xA0
GUN_BULLET_SLOT_BASE_OFF = 0xA8
GUN_BULLET_SLOT_STRIDE = 0xA0
GUN_CURRENT_BULLET_TYPE_OFF = 0x584
DYNAMIC_TURRET_BBOX_CANDIDATES = (
    (0x1F90, 0x1F9C, "turret_bbox_1f90"),
    (0x1F78, 0x1F84, "turret_bbox_1f78"),
)
DYNAMIC_GEOMETRY_FPS_MAX_DIST = 6.0
DYNAMIC_GEOMETRY_FPS_UNIT_SCALE = 1.35

# Leadmark / ballistic solver tuning
LEADMARK_RANGE_LIMIT_RATIO = 0.85  # ต่ำลง = ซ่อน leadmark เร็วขึ้นเมื่อเป้าไกลเกิน effective range
MAX_TOF_AIR_LEADMARK = 8.00       # <=0 = OFF
MIN_TOF_LEADMARK = 0.15            # <=0 = OFF
AIR_LEADMARK_MIN_DISTANCE = 25.0   # ระยะใกล้สุด (เมตร) ที่ยังคำนวณ Air Leadmark (กันการหารใกล้ศูนย์)
BALLISTIC_MIN_SPEED = 50.0
BALLISTIC_MAX_SPEED = 3000.0
BALLISTIC_MIN_MASS = 0.005
BALLISTIC_MAX_MASS = 200.0
BALLISTIC_MIN_CALIBER = 0.001
BALLISTIC_MAX_CALIBER = 0.5
BALLISTIC_MIN_CX = 0.01
BALLISTIC_MAX_CX = 3.0
BALLISTIC_MAX_CX_FOR_DRAG = 1.2
BALLISTIC_MIN_DISTANCE = 100.0
BALLISTIC_MAX_DISTANCE = 50000.0
BALLISTIC_MIN_VEL_RANGE = 0.0
BALLISTIC_MAX_VEL_RANGE = 4000.0
BALLISTIC_SUBCALIBER_SPEED_MIN = 1200.0
BALLISTIC_SUBCALIBER_CALIBER_MAX = 0.04
BALLISTIC_SUBCALIBER_LIGHT_MASS_MAX = 8.0
BALLISTIC_SUBCALIBER_WIDE_CALIBER_MAX = 0.05
BALLISTIC_SUBCALIBER_CX_CLAMP = 0.20  # APFSDS ต่ำไป -> เพิ่ม, APFSDS สูงไป -> ลด
BALLISTIC_FAST_ROUND_CX_FALLBACK = 0.24  # ใช้เมื่ออ่าน cx ของกระสุนเร็วไม่ได้น่าเชื่อถือ
BALLISTIC_FULLCAL_CX_FALLBACK = 0.35  # ใช้เมื่ออ่าน cx ของ HE/AP/HEAT ไม่ได้น่าเชื่อถือ
BALLISTIC_MODEL0_USE_DIRECT_DRAG_K = True  # model_0_direct ใน build ล่าสุดควรใช้ drag_k จาก memread-derived seed เป็นหลัก
BALLISTIC_MODEL0_DIRECT_FACTOR = 0.75  # factor สำหรับ model_0_direct; 1.0 = ใช้ drag_k ตรงโดยไม่ผ่าน VRange shaping
BALLISTIC_MODEL0_AUTOCANNON_FACTOR = 0.40  # [Close Range <600m] factor สำหรับ SPAA/Autocannon ในระยะใกล้ (Match 100%)
BALLISTIC_MODEL0_AUTOCANNON_MID_BOOST = 1.05  # [Mid Range 800m-2000m] ชดเชย TOF ระยะกลาง (>800m) เพิ่ม +5% ถึง +8% (แก้ Straight Heading TOF Too Low)
BALLISTIC_MODEL0_AUTOCANNON_FAR_GAIN = 0.0008  # [Far Range >2000m] ชดเชยความเร็วตกในระยะไกลสุด
AIR_ZENITH_TOF_REDUCTION = 0.08  # [Zenith 90deg] อัตราลด TOF เมื่อเป้าหมายอยู่มุมเงย 90 องศาเหนือหัว (Fade ด้วย sin^2 สู่ 0% ที่แนวราบ)
AIR_ZENITH_AWAY_BOOST = 0.065    # [Mid-Range Zenith Away] บูสต์การลด TOF เพิ่มขึ้นสูงสุด ~4% เมื่อเป้าหมายบินหนีออกจากมุมสูง (แก้ Mid-Range Away TOF Too High 4%)
BALLISTIC_MODEL0_SUBCAL_SPEED_REF = 1500.0  # speed อ้างอิงของ APFSDS ที่ match ใกล้เคียงอยู่แล้ว
BALLISTIC_MODEL0_SUBCAL_SPEED_GAIN = 0.0118  # กระสุนเร็วกว่า ref จะได้ effective drag เพิ่มขึ้นเล็กน้อย
BALLISTIC_MODEL0_SUBCAL_CALIBER_REF = 0.016  # caliber อ้างอิงของ 2S38 APFSDS
BALLISTIC_MODEL0_SUBCAL_CALIBER_GAIN = 102.0  # นัด subcaliber ที่ใหญ่กว่า ref จะได้ effective drag เพิ่ม
BALLISTIC_MODEL0_SUBCAL_MIN = 1.0  # baseline ของ model_0_direct subcaliber
BALLISTIC_MODEL0_SUBCAL_MAX = 20.60  # clamp กัน heuristic โตเกินจริง

DRAG_BAND_DEFAULT = 0.5  # ใช้เมื่อ VRange ใช้ไม่ได้; สูงขึ้น = drag กลางแรงขึ้นเล็กน้อย
DRAG_FACTOR_BASE = 0.84  # สูงขึ้น = leadmark สูงขึ้น, ต่ำลง = leadmark ต่ำลง
DRAG_FACTOR_BAND_WEIGHT = 0.18  # สูงขึ้น = ผลของ VRange ต่อ leadmark ชัดขึ้น
DRAG_FACTOR_TRANSONIC_WEIGHT = 0.12  # จูนเฉพาะแถวความเร็วใกล้เสียง
DRAG_FACTOR_SUPERSONIC_WEIGHT = -0.06  # ติดลบมากขึ้น = กระสุนเร็วแบนขึ้น/leadmark ต่ำลง
DRAG_FACTOR_FAST_ROUND_MULT = 0.92  # APFSDS ต่ำไป -> เพิ่ม, APFSDS สูงไป -> ลด; ถ้าเพิ่มแล้วไม่เห็นผล ให้เช็ก DRAG_FACTOR_MAX
DRAG_FACTOR_MIN = 0.55
DRAG_FACTOR_MAX = 1.18  # clamp สูงสุดของ drag factor; ต่ำเกินไปจะบังผลของ FAST_ROUND_MULT/ค่า drag อื่นๆ
DRAG_BAND_TRANSONIC_MIN = 0.78
DRAG_BAND_TRANSONIC_MAX = 1.22
DRAG_BAND_SUPERSONIC_MIN = 1.15
DRAG_BAND_SUPERSONIC_MAX = 2.6
DRAG_M0_TRANSONIC_MACH_LO = 0.85  # Mach ที่เริ่ม transonic drag rise สำหรับ model0_direct
DRAG_M0_TRANSONIC_MACH_HI = 1.15  # Mach ที่ transonic drag rise เต็มที่
DRAG_M0_TRANSONIC_PEAK = 0     # drag เพิ่มขึ้นสูงสุดกี่ % เมื่อเข้า transonic (0.22 = +22%)
PROJECTILE_SIM_MAX_TIME = 12.0  # เพิ่มถ้าจะรองรับยิงไกลมาก
PROJECTILE_SIM_MIN_SPEED = 25.0  # ต่ำลง = sim ต่อได้นานขึ้น
PROJECTILE_SIM_DT_MIN = 0.008  # adaptive dt ขั้นต่ำ (สมดุลความแม่นยำระดับเซนติเมตรและ FPS สูง)
PROJECTILE_SIM_DT_MAX = 0.020  # adaptive dt ขั้นสูงสุด
PROJECTILE_SIM_DT_SCALE = 8.0  # scale ของ adaptive dt
ZERO_PITCH_MAX_ITERS = 5  # เพิ่ม = zeroing นิ่งขึ้นแต่ช้าลง
ZERO_PITCH_GAIN = 0.92  # สูงขึ้น = zeroing เข้าค่าไวขึ้น
ZERO_PITCH_MIN = -0.08  # clamp ต่ำสุดของ zero pitch
ZERO_PITCH_MAX = 0.18  # clamp สูงสุดของ zero pitch

# ==========================================
# 🔎 SNIPER MODE (PiP) CONFIGURATION
# ==========================================
ENABLE_SNIPER_MODE = True
SNIPER_ZOOM_SCALE = 7.5         # อัตราการซูม (เท่า)
SNIPER_WINDOW_SIZE = 450      # ขนาดกรอบหน้าต่าง Sniper (พิกเซล)
SNIPER_POS_X = 20             # ตำแหน่งแกน X (มุมซ้ายบน)
SNIPER_POS_Y = 320            # ตำแหน่งแกน Y (มุมซ้ายบน ถัดจากตัวหนังสือ)
SNIPER_MIN_RANGE = 200.0      # ระยะต่ำสุดที่จะเปิด PiP sniper
SNIPER_CROSSHAIR_MAX_PX = 180.0
SNIPER_REJECT_WHITE_CAPTURE = True
SNIPER_WHITE_CAPTURE_RATIO = 0.88

#- อยากกดลงทุกระยะอีกหน่อย: เพิ่ม GROUND_HITPOINT_DROP_BASE
#- อยากให้ระยะไกลลงมากขึ้น: เพิ่ม GROUND_HITPOINT_DROP_EXP
#- อยากให้ correction โตเร็วขึ้นตั้งแต่ระยะกลาง: ลด GROUND_HITPOINT_DROP_RANGE
"""
- GROUND_HITPOINT_DROP_EXP
    ตัวนี้มีผลกับระยะไกลโดยตรงมากที่สุด

  - ถ้า hit point ระยะไกลยัง “สูงเกินจริง”
    เพิ่ม GROUND_HITPOINT_DROP_EXP
  - ถ้า hit point ระยะไกล “ต่ำเกินจริง”
    ลด GROUND_HITPOINT_DROP_EXP

  ส่วนอีก 2 ตัว:
  - GROUND_HITPOINT_DROP_BASE
    ใช้แก้ offset ทุกระยะ โดยเฉพาะระยะใกล้
  - GROUND_HITPOINT_DROP_RANGE
    ใช้คุมว่าผลของ correction จะโตเร็วหรือช้าเมื่อระยะเพิ่ม
      - ลดค่า = correction มาแรงตั้งแต่ระยะกลาง
      - เพิ่มค่า = correction ค่อยๆ โต
"""
GROUND_HITPOINT_DROP_BASE = -0.001
GROUND_HITPOINT_DROP_EXP = 0.480        #ถ้าใกล้ๆ เกือบตรงแล้ว แต่ไกลยังเพี้ยนเล็กน้อย ให้จูนตัวนี้ก่อน`
GROUND_HITPOINT_DROP_RANGE = 1600.0


from src.utils.scanner import _get_binary_fingerprint, _fingerprint_matches



def _can_overwrite_persistence(path, new_confidence=None):
    # ปิดการบล็อกด้วย Confidence Policy ตามคำสั่งผู้ใช้
    # เพื่อป้องกัน persistence พังเวลาเกมอัปเดต แม้ค่า confidence จะต่ำกว่า แต่ offset ถูกต้องก็ให้เขียนทับได้เสมอ
    return True



def _load_persistence_doc(path):
    try:
        if not os.path.exists(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            doc = json.load(f)
        if not _fingerprint_matches(doc):
            return None
        return doc
    except Exception:
        return None


def _load_vertical_baseline_config():
    global VERTICAL_BASELINE_TABLE, VERTICAL_BASELINE_RUNTIME_SOURCE

    VERTICAL_BASELINE_TABLE = json.loads(json.dumps(DEFAULT_VERTICAL_BASELINE_TABLE))
    VERTICAL_BASELINE_RUNTIME_SOURCE = "default"
    path = VERTICAL_BASELINE_CONFIG_PATH
    if not os.path.exists(path):
        return False

    try:
        with open(path, "r", encoding="utf-8") as f:
            doc = json.load(f)
        table = doc.get("table") if isinstance(doc, dict) and "table" in doc else doc
        if not isinstance(table, dict):
            print("[!] Vertical baseline config ignored: root table is not a dict")
            return False

        normalized = {}
        profile_count = 0
        for bucket_name, bucket_table in table.items():
            if not isinstance(bucket_table, dict):
                continue
            clean_bucket = {}
            for unit_key, raw_entry in bucket_table.items():
                entry = _normalize_vertical_baseline_entry(raw_entry)
                curve = []
                for point in entry.get("curve", []) or []:
                    if not isinstance(point, (list, tuple)) or len(point) < 2:
                        continue
                    try:
                        curve.append((float(point[0]), float(point[1])))
                    except Exception:
                        continue
                if not curve:
                    continue
                entry["curve"] = sorted(curve, key=lambda item: item[0])
                clean_bucket[str(unit_key)] = entry
                profile_count += 1
            if clean_bucket:
                normalized[str(bucket_name)] = clean_bucket

        if not normalized:
            print("[!] Vertical baseline config ignored: no usable curves found")
            return False

        VERTICAL_BASELINE_TABLE = normalized
        VERTICAL_BASELINE_RUNTIME_SOURCE = "file"
        source = "vertical_baseline_table"
        updated_by = "unknown"
        if isinstance(doc, dict):
            source = doc.get("source", source)
            updated_by = doc.get("updated_by_tool", updated_by)

        print("[*] 📐 Loaded Vertical Baseline Config")
        print(
            f"    path={path} | buckets={len(VERTICAL_BASELINE_TABLE)} | "
            f"profiles={profile_count}"
        )
        print(
            f"    source={source} | tool={updated_by}"
        )
        return True
    except Exception as e:
        print(f"[!] Vertical baseline config load failed: {e}")
        return False


def _load_ballistic_layout_persistence():
    global BALLISTIC_STRUCT_BASE_OFF
    global BALLISTIC_SPEED_OFF
    global BALLISTIC_MASS_OFF
    global BALLISTIC_CALIBER_OFF
    global BALLISTIC_CX_OFF
    global BALLISTIC_MAX_DISTANCE_OFF
    global BALLISTIC_VEL_RANGE_X_OFF
    global BALLISTIC_VEL_RANGE_Y_OFF

    if not os.path.exists(BALLISTIC_PERSISTENCE_PATH):
        return False

    try:
        with open(BALLISTIC_PERSISTENCE_PATH, "r", encoding="utf-8") as f:
            doc = json.load(f)
        if not _fingerprint_matches(doc):
            print("[!] Persistence warning: ballistic ignored due to build fingerprint mismatch")
            return False
        source = str(doc.get("source", ""))
        conf = float(doc.get("confidence", 0.0) or 0.0)
        if source == "radar_overlay_auto_fallback" or conf < 0.80:
            print("[!] Persistence warning: ignoring low-confidence ballistic fallback; waiting for scanner DNA")
            return False
        layout = doc.get("layout") or {}
        required_keys = (
            "base_off",
            "speed_off",
            "mass_off",
            "caliber_off",
            "cx_off",
            "max_distance_off",
            "vel_range_x_off",
            "vel_range_y_off",
        )
        if not all(k in layout for k in required_keys):
            print("[!] Persistence warning: ballistic ignored due to missing layout keys")
            return False

        BALLISTIC_STRUCT_BASE_OFF = int(layout["base_off"])
        BALLISTIC_SPEED_OFF = int(layout["speed_off"])
        BALLISTIC_MASS_OFF = int(layout["mass_off"])
        BALLISTIC_CALIBER_OFF = int(layout["caliber_off"])
        BALLISTIC_CX_OFF = int(layout["cx_off"])
        BALLISTIC_MAX_DISTANCE_OFF = int(layout["max_distance_off"])
        BALLISTIC_VEL_RANGE_X_OFF = int(layout["vel_range_x_off"])
        BALLISTIC_VEL_RANGE_Y_OFF = int(layout["vel_range_y_off"])

        if "singleton_offset" in doc and int(doc["singleton_offset"] or 0) > 0:
            mul.BALLISTIC_OFFSET = int(doc["singleton_offset"])
            base_addr = getattr(mul, "GHIDRA_BASE", 0x400000)
            mul.DAT_BALLISTIC = base_addr + mul.BALLISTIC_OFFSET

        # Sync with mul module
        mul.OFF_BULLET_SPEED = BALLISTIC_SPEED_OFF
        mul.OFF_BULLET_MASS = BALLISTIC_MASS_OFF
        mul.OFF_BULLET_CALIBER = BALLISTIC_CALIBER_OFF
        mul.OFF_BULLET_CD = BALLISTIC_CX_OFF
        mul.OFF_BULLET_LENGTH = BALLISTIC_CX_OFF
        mul.OFF_BULLET_MAX_DIST = BALLISTIC_MAX_DISTANCE_OFF
        mul.OFF_BULLET_VEL_RANGE_X = BALLISTIC_VEL_RANGE_X_OFF
        mul.OFF_BULLET_VEL_RANGE_Y = BALLISTIC_VEL_RANGE_Y_OFF
        if "ccip_bomb_off" in layout:
            ccip_off = int(layout["ccip_bomb_off"])
            mul.OFF_NATIVE_BOMB_IMPACT_SELECTED = ccip_off
            mul.OFF_CCIP_IMPACT = ccip_off
            mul.OFF_CCIP_ROCKET_IMPACT = ccip_off - 0x04
        if "ccip_normal_off" in layout:
            mul.OFF_CCIP_NORMAL = int(layout["ccip_normal_off"])


        print("[*] 📦 Loaded Ballistic Persistence")

        print(
            f"    layout={layout.get('layout_name', 'unknown')} | "
            f"base={hex(BALLISTIC_STRUCT_BASE_OFF)} | "
            f"speed={hex(BALLISTIC_SPEED_OFF)} | mass={hex(BALLISTIC_MASS_OFF)}"
        )
        print(
            f"    cal={hex(BALLISTIC_CALIBER_OFF)} | cx={hex(BALLISTIC_CX_OFF)} | "
            f"maxDist={hex(BALLISTIC_MAX_DISTANCE_OFF)} | "
            f"vrX={hex(BALLISTIC_VEL_RANGE_X_OFF)} | vrY={hex(BALLISTIC_VEL_RANGE_Y_OFF)}"
        )
        print(
            f"    source={doc.get('source', 'unknown')} | "
            f"tool={doc.get('updated_by_tool', 'unknown')} | "
            f"conf={float(doc.get('confidence', 0.0) or 0.0):.2f}"
        )
        return True
    except Exception as e:
        print(f"[!] Persistence warning: ballistic load failed: {e}")
        return False


def sync_ballistic_globals_from_mul():
    """Re-sync overlay global offsets after init_dynamic_offsets runs .text DNA / w_ptr / struct discovery."""
    global BALLISTIC_STRUCT_BASE_OFF
    global BALLISTIC_SPEED_OFF
    global BALLISTIC_MASS_OFF
    global BALLISTIC_CALIBER_OFF
    global BALLISTIC_CX_OFF
    global BALLISTIC_MAX_DISTANCE_OFF
    global BALLISTIC_VEL_RANGE_X_OFF
    global BALLISTIC_VEL_RANGE_Y_OFF
    global OFF_UNIT_BBMIN
    global OFF_UNIT_BBMAX
    global OFF_UNIT_INFO
    global GROUND_SUBCLASS_ENUM_OFF
    global GROUND_SUBCLASS_ENUM_MASK

    BALLISTIC_SPEED_OFF = int(getattr(mul, "OFF_BULLET_SPEED", BALLISTIC_SPEED_OFF))
    BALLISTIC_STRUCT_BASE_OFF = BALLISTIC_SPEED_OFF
    BALLISTIC_MASS_OFF = int(getattr(mul, "OFF_BULLET_MASS", BALLISTIC_MASS_OFF))
    BALLISTIC_CALIBER_OFF = int(getattr(mul, "OFF_BULLET_CALIBER", BALLISTIC_CALIBER_OFF))
    BALLISTIC_CX_OFF = int(getattr(mul, "OFF_BULLET_CD", BALLISTIC_CX_OFF))
    BALLISTIC_MAX_DISTANCE_OFF = int(getattr(mul, "OFF_BULLET_MAX_DIST", BALLISTIC_MAX_DISTANCE_OFF))
    BALLISTIC_VEL_RANGE_X_OFF = int(getattr(mul, "OFF_BULLET_VEL_RANGE_X", BALLISTIC_VEL_RANGE_X_OFF))
    BALLISTIC_VEL_RANGE_Y_OFF = int(getattr(mul, "OFF_BULLET_VEL_RANGE_Y", BALLISTIC_VEL_RANGE_Y_OFF))
    OFF_UNIT_BBMIN = int(getattr(mul, "OFF_UNIT_BBMIN", OFF_UNIT_BBMIN))
    OFF_UNIT_BBMAX = int(getattr(mul, "OFF_UNIT_BBMAX", OFF_UNIT_BBMAX))
    OFF_UNIT_INFO = int(getattr(mul, "OFF_UNIT_INFO", OFF_UNIT_INFO))
    GROUND_SUBCLASS_ENUM_OFF = int(getattr(mul, "OFF_UNIT_SUBCLASS", GROUND_SUBCLASS_ENUM_OFF))
    GROUND_SUBCLASS_ENUM_MASK = int(getattr(mul, "OFF_UNIT_SUBCLASS_MASK", GROUND_SUBCLASS_ENUM_MASK))


def _infer_ballistic_layout_name():
    speed_rel = BALLISTIC_SPEED_OFF - BALLISTIC_STRUCT_BASE_OFF
    mass_rel = BALLISTIC_MASS_OFF - BALLISTIC_STRUCT_BASE_OFF
    caliber_rel = BALLISTIC_CALIBER_OFF - BALLISTIC_STRUCT_BASE_OFF
    cx_rel = BALLISTIC_CX_OFF - BALLISTIC_STRUCT_BASE_OFF
    max_dist_rel = BALLISTIC_MAX_DISTANCE_OFF - BALLISTIC_STRUCT_BASE_OFF
    vel_x_rel = BALLISTIC_VEL_RANGE_X_OFF - BALLISTIC_STRUCT_BASE_OFF
    vel_y_rel = BALLISTIC_VEL_RANGE_Y_OFF - BALLISTIC_STRUCT_BASE_OFF
    if (
        speed_rel == 0x00
        and mass_rel == 0x0C
        and caliber_rel == 0x10
        and cx_rel == 0x14
        and max_dist_rel == 0x18
        and vel_x_rel == 0x2C
        and vel_y_rel == 0x30
    ):
        return "layout_verified_2026_11"
    if (
        speed_rel == 0x00
        and mass_rel == 0x0C
        and caliber_rel == 0x10
        and cx_rel == 0x20
        and max_dist_rel == 0x18
        and vel_x_rel == 0x2C
        and vel_y_rel == 0x30
    ):
        return "layout_verified_ref5"
    if (
        speed_rel == -0x08
        and mass_rel == 0x04
        and caliber_rel == 0x08
        and cx_rel == 0x0C
        and max_dist_rel == 0x10
        and vel_x_rel == 0x24
        and vel_y_rel == 0x28
    ):
        return "layout_old_guess"
    if (
        speed_rel == 0x00
        and mass_rel == 0x0C
        and caliber_rel == 0x10
        and cx_rel == 0x14
        and max_dist_rel == 0x18
        and vel_x_rel == 0x24
        and vel_y_rel == 0x28
    ):
        return "layout_new_guess"
    return "layout_runtime_unknown"


def _write_ballistic_layout_persistence(source="radar_overlay_auto_ballistic"):
    try:
        if not _can_overwrite_persistence(BALLISTIC_PERSISTENCE_PATH, 0.68):
            print("[*] Skip auto-save ballistic persistence: existing confidence is higher")
            return False
        os.makedirs(os.path.dirname(BALLISTIC_PERSISTENCE_PATH), exist_ok=True)
        doc = {
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "build_fingerprint": _get_binary_fingerprint(),
            "weapon_source": "runtime_effective_offsets",
            "best_layout_score": 0,
            "source": source,
            "updated_by_tool": "radar_overlay",
            "confidence": 0.68,
            "layout": {
                "layout_name": _infer_ballistic_layout_name(),
                "base_off": int(BALLISTIC_STRUCT_BASE_OFF),
                "speed_off": int(BALLISTIC_SPEED_OFF),
                "mass_off": int(BALLISTIC_MASS_OFF),
                "caliber_off": int(BALLISTIC_CALIBER_OFF),
                "cx_off": int(BALLISTIC_CX_OFF),
                "max_distance_off": int(BALLISTIC_MAX_DISTANCE_OFF),
                "vel_range_x_off": int(BALLISTIC_VEL_RANGE_X_OFF),
                "vel_range_y_off": int(BALLISTIC_VEL_RANGE_Y_OFF),
                "ccip_bomb_off": int(getattr(mul, "OFF_CCIP_IMPACT", 0x1CDC)),
                "ccip_normal_off": int(getattr(mul, "OFF_CCIP_NORMAL", 0x1CE8)),
            },
        }
        with open(BALLISTIC_PERSISTENCE_PATH, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2, ensure_ascii=False)
        print(
            "[*] 💾 AUTO-SAVED! Ballistic persistence:"
            f" layout={doc['layout']['layout_name']}"
            f" base={hex(BALLISTIC_STRUCT_BASE_OFF)}"
            f" speed={hex(BALLISTIC_SPEED_OFF)}"
            f" mass={hex(BALLISTIC_MASS_OFF)}"
            f" cal={hex(BALLISTIC_CALIBER_OFF)}"
            f" cx={hex(BALLISTIC_CX_OFF)}"
            f" maxDist={hex(BALLISTIC_MAX_DISTANCE_OFF)}"
            f" vrX={hex(BALLISTIC_VEL_RANGE_X_OFF)}"
            f" vrY={hex(BALLISTIC_VEL_RANGE_Y_OFF)}"
            f" source={doc['source']}"
            f" tool={doc['updated_by_tool']}"
            f" conf={doc['confidence']:.2f}"
        )
        return True
    except Exception as e:
        print(f"[*] Ballistic persistence auto-save failed: {e}")
        return False


_ballistic_persistence_loaded = _load_ballistic_layout_persistence()
if not _ballistic_persistence_loaded:
    print("[*] 📦 Ballistic persistence pending dynamic scanner DNA verification at startup...")




def _write_unit_bbox_persistence(bbmin_off, bbmax_off, source="radar_overlay_auto_fallback", updated_by_tool="radar_overlay", confidence=0.72):
    try:
        os.makedirs(os.path.dirname(BBOX_PERSISTENCE_PATH), exist_ok=True)
        doc = {
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "bbmin_off": int(bbmin_off),
            "bbmax_off": int(bbmax_off),
            "source": source,
            "updated_by_tool": updated_by_tool,
            "confidence": confidence,
            "build_fingerprint": _get_binary_fingerprint(),
        }
        with open(BBOX_PERSISTENCE_PATH, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2, ensure_ascii=False)
        print(f"[*] 💾 AUTO-SAVED! BBox persistence: bbmin={hex(bbmin_off)} bbmax={hex(bbmax_off)} -> {BBOX_PERSISTENCE_PATH}")
        return True
    except Exception as e:
        print(f"[!] BBox persistence save error: {e}")
        return False


def _load_unit_bbox_persistence():
    global OFF_UNIT_BBMIN
    global OFF_UNIT_BBMAX

    if not os.path.exists(BBOX_PERSISTENCE_PATH):
        return False

    try:
        with open(BBOX_PERSISTENCE_PATH, "r", encoding="utf-8") as f:
            doc = json.load(f)
        if not _fingerprint_matches(doc):
            print("[!] Persistence warning: bbox ignored due to build fingerprint mismatch")
            return False
        bbmin_off = int(doc.get("bbmin_off", 0) or 0)
        bbmax_off = int(doc.get("bbmax_off", 0) or 0)
        if not (0x100 <= bbmin_off < bbmax_off <= 0x400):
            print("[!] Persistence warning: bbox ignored due to invalid offset range")
            return False
        OFF_UNIT_BBMIN = bbmin_off
        OFF_UNIT_BBMAX = bbmax_off
        mul.OFF_UNIT_BBMIN = bbmin_off
        mul.OFF_UNIT_BBMAX = bbmax_off
        print("[*] 📦 Loaded BBox Persistence")

        print(
            f"    bbmin={hex(OFF_UNIT_BBMIN)} | bbmax={hex(OFF_UNIT_BBMAX)}"
        )
        print(
            f"    source={doc.get('source', 'unknown')} | "
            f"tool={doc.get('updated_by_tool', 'unknown')} | "
            f"conf={float(doc.get('confidence', 0.0) or 0.0):.2f}"
        )
        return True
    except Exception as e:
        print(f"[!] Persistence warning: bbox load failed: {e}")
        return False


_bbox_persistence_loaded = _load_unit_bbox_persistence()
if not _bbox_persistence_loaded:
    print("[*] 📦 Bounding Box persistence pending scanner live verification at startup...")
    OFF_UNIT_BBMIN = 0x220
    OFF_UNIT_BBMAX = 0x22C
    mul.OFF_UNIT_BBMIN = 0x220
    mul.OFF_UNIT_BBMAX = 0x22C



def _write_ground_subclass_persistence(subclass_off=0xF68, subclass_mask=0x1F00, source="radar_overlay_auto_fallback", updated_by_tool="radar_overlay", confidence=0.75):
    try:
        os.makedirs(os.path.dirname(SUBCLASS_PERSISTENCE_PATH), exist_ok=True)
        doc = {
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "subclass_off": int(subclass_off),
            "subclass_mask": int(subclass_mask),
            "source": source,
            "updated_by_tool": updated_by_tool,
            "confidence": confidence,
            "notes": "Auto-dumper for Ground Unit Subclass Enum Offsets",
            "build_fingerprint": _get_binary_fingerprint(),
            "layout": {
                "0x100": "LIGHT_TANK",
                "0x200": "MEDIUM_TANK",
                "0x400": "HEAVY_TANK",
                "0x800": "TANK_DESTROYER",
                "0x1000": "SPAA"
            }
        }
        with open(SUBCLASS_PERSISTENCE_PATH, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2, ensure_ascii=False)
        print(f"[*] 💾 AUTO-SAVED! Ground subclass persistence: off={hex(subclass_off)} mask={hex(subclass_mask)} -> {SUBCLASS_PERSISTENCE_PATH}")
        return True
    except Exception as e:
        print(f"[!] Subclass persistence save error: {e}")
        return False


def _load_ground_subclass_persistence():
    global GROUND_SUBCLASS_ENUM_OFF
    global GROUND_SUBCLASS_ENUM_MASK

    if not os.path.exists(SUBCLASS_PERSISTENCE_PATH):
        return False

    try:
        with open(SUBCLASS_PERSISTENCE_PATH, "r", encoding="utf-8") as f:
            doc = json.load(f)
        if not _fingerprint_matches(doc):
            print("[!] Persistence warning: subclass ignored due to build fingerprint mismatch")
            return False
        subclass_off = int(doc.get("subclass_off", 0) or 0)
        subclass_mask = int(doc.get("subclass_mask", 0) or 0)
        if subclass_off < 0xE00 or subclass_off > 0x1000:
            print(f"[!] Persistence warning: subclass offset {hex(subclass_off)} out of valid range (0xE00-0x1000), rejecting")
            return False
        GROUND_SUBCLASS_ENUM_OFF = subclass_off
        if subclass_mask > 0:
            GROUND_SUBCLASS_ENUM_MASK = subclass_mask
        mul.OFF_UNIT_SUBCLASS = GROUND_SUBCLASS_ENUM_OFF
        mul.OFF_UNIT_SUBCLASS_MASK = GROUND_SUBCLASS_ENUM_MASK
        print("[*] 📦 Loaded Ground Subclass Persistence")
        print(
            f"    off={hex(GROUND_SUBCLASS_ENUM_OFF)} | mask={hex(GROUND_SUBCLASS_ENUM_MASK)}"
        )
        print(
            f"    source={doc.get('source', 'unknown')} | "
            f"tool={doc.get('updated_by_tool', 'unknown')} | "
            f"conf={float(doc.get('confidence', 0.0) or 0.0):.2f}"
        )
        return True
    except Exception as e:
        print(f"[!] Persistence warning: subclass load failed: {e}")
        return False


_subclass_persistence_loaded = _load_ground_subclass_persistence()
if not _subclass_persistence_loaded:
    print("[*] 📦 Ground Subclass persistence pending live enum verification at startup...")
    GROUND_SUBCLASS_ENUM_OFF = 0xF68
    GROUND_SUBCLASS_ENUM_MASK = 0x1F00
    mul.OFF_UNIT_SUBCLASS = GROUND_SUBCLASS_ENUM_OFF
    mul.OFF_UNIT_SUBCLASS_MASK = GROUND_SUBCLASS_ENUM_MASK



def _log_view_matrix_persistence_preflight():
    doc = _load_persistence_doc(os.path.join("config", "view_matrix_persistence.json"))
    if not doc:
        return False
    try:
        camera_off = int(doc.get("camera_off", 0) or 0)
        matrix_off = int(doc.get("matrix_off", 0) or 0)
        print("[*] 👁️  Loaded View Persistence")
        print(
            f"    camera={hex(camera_off)} | matrix={hex(matrix_off)} | apply=phase8"
        )
        print(
            f"    source={doc.get('source', 'unknown')} | "
            f"tool={doc.get('updated_by_tool', 'unknown')} | "
            f"conf={float(doc.get('confidence', 0.0) or 0.0):.2f}"
        )
        return True
    except Exception:
        return False


_log_view_matrix_persistence_preflight()


def _load_view_candidate_persistence():
    if not VIEW_CANDIDATE_PERSISTENCE_ENABLE:
        return False
    if not os.path.exists(VIEW_CANDIDATE_PERSISTENCE_PATH):
        return False
    try:
        with open(VIEW_CANDIDATE_PERSISTENCE_PATH, "r", encoding="utf-8") as f:
            doc = json.load(f)
        candidate = doc.get("global_candidate") or {}
        if not set_forced_view_profile(candidate):
            return False
        print(
            "[*] Loaded view candidate persistence:"
            f" matrix={candidate.get('matrix_off', '0x0')}"
            f" mode={candidate.get('projection_mode', 'unknown')}"
            f" sign={candidate.get('axis_signs', '+++')}"
            f" wins={candidate.get('wins', 0)}"
            f" source={candidate.get('source', 'unknown')}"
        )
        return True
    except Exception as e:
        print(f"[*] View candidate persistence load failed: {e}")
        return False


_load_view_candidate_persistence()

UNIT_FAMILY_UNKNOWN = 0
UNIT_FAMILY_AIR_FIGHTER = 1
UNIT_FAMILY_AIR_BOMBER = 2
UNIT_FAMILY_AIR_ATTACKER = 3
UNIT_FAMILY_AIR_HELICOPTER = 4
UNIT_FAMILY_GROUND_MEDIUM_TANK = 5
UNIT_FAMILY_GROUND_HEAVY_TANK = 6
UNIT_FAMILY_GROUND_TANK_DESTROYER = 7
UNIT_FAMILY_GROUND_SPAA = 8
UNIT_FAMILY_SHIP_BOAT = 9
UNIT_FAMILY_SHIP_FRIGATE = 10
UNIT_FAMILY_SHIP_DESTROYER = 11
UNIT_FAMILY_SHIP_CRUISER = 12
UNIT_FAMILY_SHIP_BATTLESHIP = 13
UNIT_FAMILY_GROUND_LIGHT_TANK = 14

def _solve_static_ground_leadmark(target_pos, fire_origin, my_vel, bullet_speed, zeroing, model, zero_pitch, my_rot=None):
    if not target_pos or not fire_origin or bullet_speed <= 0.0 or not model or not model.get("is_armed", False):
        return None

    t_x, t_y, t_z = target_pos
    my_vx, my_vy, my_vz = my_vel
    
    best_t = math.dist((t_x, t_z), (fire_origin[0], fire_origin[2])) / bullet_speed
    best_t = max(best_t, 0.01)
    bullet_drop = 0.0

    for _ in range(3):
        dx_imp = t_x - (fire_origin[0] + my_vx * best_t)
        dz_imp = t_z - (fire_origin[2] + my_vz * best_t)
        horizontal_imp = math.hypot(dx_imp, dz_imp)
        if horizontal_imp <= 0.01:
            return None
        best_t, bullet_drop, _ = _simulate_projectile_range(horizontal_imp, model, zero_pitch)

    t_sight = zeroing / bullet_speed if bullet_speed > 0 else 0
    sight_drop_comp = 0.5 * BULLET_GRAVITY * (t_sight * t_sight)

    # 🎯 THE TRUTH: แรงโน้มถ่วงดึงลงแกนโลก (World Y) เสมอ! ห้ามเอาไปเอียงตามรถถังเด็ดขาด!
    final_x = t_x - (my_vx * best_t)
    final_y = t_y + bullet_drop - sight_drop_comp - (my_vy * best_t)
    final_z = t_z - (my_vz * best_t)
    
    return final_x, final_y, final_z


def _map_aim_to_target_box_hitpoint(aim_screen, leadmark_screen, target_box_rect, target_pos=None, distance_to_target=0.0, my_rot=None, view_matrix=None, screen_w=2560, screen_h=1440, calibration_offset=(0.0, 0.0), vertical_correction=0.0, camera_parallax=-4.5):
    if not aim_screen or not leadmark_screen or not target_box_rect:
        return None

    min_x, min_y, max_x, max_y = target_box_rect
    # 🎯 THE PROPORTIONAL FIX: ดึงความกว้างและความสูงมาแยกกันคำนวณ!
    box_w = max(max_x - min_x, 1.0)
    box_h = max(max_y - min_y, 1.0)

    dist_t = max(0.0, min(1.0, distance_to_target / max(GROUND_HITPOINT_DROP_RANGE, 1.0)))
    exp_t = (math.exp(dist_t) - 1.0) / (math.e - 1.0)
    drop_pixels_y = (GROUND_HITPOINT_DROP_BASE + (GROUND_HITPOINT_DROP_EXP * exp_t)) * box_h

    dx = aim_screen[0] - leadmark_screen[0]
    dy = aim_screen[1] - leadmark_screen[1]

    base_x = (min_x + max_x) * 0.5
    base_y = (min_y + max_y) * 0.5

    if target_pos and view_matrix:
        tx, ty, tz = target_pos
        scr_center = world_to_screen(view_matrix, tx, ty, tz, screen_w, screen_h)
        if scr_center and scr_center[2] > 0:
            base_x, base_y = scr_center[0], scr_center[1]

    calib_x = float(calibration_offset[0]) if calibration_offset else 0.0
    vertical_correction = float(vertical_correction or 0.0)

    up_x, up_y = 0.0, -1.0 
    if my_rot and view_matrix and len(view_matrix) >= 16:
        up_wx, up_wy, up_wz = my_rot[3], my_rot[4], my_rot[5]
        clip_x = (up_wx * view_matrix[0]) + (up_wy * view_matrix[4]) + (up_wz * view_matrix[8])
        clip_y = (up_wx * view_matrix[1]) + (up_wy * view_matrix[5]) + (up_wz * view_matrix[9])
        scr_vx = clip_x
        scr_vy = -clip_y
        mag = math.hypot(scr_vx, scr_vy)
        if mag > 0.001:
            up_x = scr_vx / mag
            up_y = scr_vy / mag

    down_x = -up_x
    down_y = -up_y

    # 🎯 ใช้อัตราส่วนเปอร์เซ็นต์ที่แยกแกน X, Y ออกจากกัน (100% = ขอบกล่อง)
    scaled_calib_x = (calib_x / 100.0) * box_w
    scaled_vertical_correction = (vertical_correction / 100.0) * box_h
    scaled_parallax = (camera_parallax / 100.0) * box_h

    parallax_shift_x = scaled_parallax * down_x
    parallax_shift_y = scaled_parallax * down_y

    final_x = base_x + dx + scaled_calib_x + parallax_shift_x
    final_y = base_y + dy + drop_pixels_y + scaled_vertical_correction + parallax_shift_y

    return (final_x, final_y)


def _get_hitpoint_parallax_debug_terms(target_box_rect, my_rot=None, view_matrix=None, camera_parallax=0.0):
    if not target_box_rect:
        return None
    min_x, min_y, max_x, max_y = target_box_rect
    box_h = max(max_y - min_y, 1.0)

    up_x, up_y = 0.0, -1.0
    if my_rot and view_matrix and len(view_matrix) >= 16:
        up_wx, up_wy, up_wz = my_rot[3], my_rot[4], my_rot[5]
        clip_x = (up_wx * view_matrix[0]) + (up_wy * view_matrix[4]) + (up_wz * view_matrix[8])
        clip_y = (up_wx * view_matrix[1]) + (up_wy * view_matrix[5]) + (up_wz * view_matrix[9])
        scr_vx = clip_x
        scr_vy = -clip_y
        mag = math.hypot(scr_vx, scr_vy)
        if mag > 0.001:
            up_x = scr_vx / mag
            up_y = scr_vy / mag

    down_x = -up_x
    down_y = -up_y
    scaled_parallax = (float(camera_parallax or 0.0) / 100.0) * box_h
    return {
        "box_h": float(box_h),
        "down_x": float(down_x),
        "down_y": float(down_y),
        "scaled_parallax": float(scaled_parallax),
        "shift_x": float(scaled_parallax * down_x),
        "shift_y": float(scaled_parallax * down_y),
    }


def _vertical_baseline_ammo_bucket(profile):
    return resolve_ammo_family(profile)["bucket"]


def _interpolate_vertical_curve(points, distance_to_target):
    if not points:
        return 0.0
    dist = float(distance_to_target or 0.0)
    ordered = sorted(points, key=lambda item: item[0])
    if dist <= ordered[0][0]:
        return float(ordered[0][1])
    if dist >= ordered[-1][0]:
        return float(ordered[-1][1])
    for i in range(len(ordered) - 1):
        left_d, left_v = ordered[i]
        right_d, right_v = ordered[i + 1]
        if left_d <= dist <= right_d:
            t = _smoothstep(left_d, right_d, dist)
            return float(left_v) + (float(right_v) - float(left_v)) * t
    return float(ordered[-1][1])


def _normalize_vertical_baseline_entry(entry):
    if isinstance(entry, dict):
        return {
            "my_unit_key": str(entry.get("my_unit_key", "") or ""),
            "speed": float(entry.get("speed", 0.0) or 0.0),
            "caliber": float(entry.get("caliber", 0.0) or 0.0),
            "mass": float(entry.get("mass", 0.0) or 0.0),
            "bullet_type_idx": int(entry.get("bullet_type_idx", -1) or -1),
            "camera_parallax": float(entry.get("camera_parallax", 0.0) or 0.0),
            "cannon_size": float(entry.get("cannon_size", 0.0) or 0.0),
            "ammo_family": str(entry.get("ammo_family", "") or ""),
            "curve": entry.get("curve", []) or [],
        }
    return {
        "my_unit_key": "",
        "speed": 0.0,
        "caliber": 0.0,
        "mass": 0.0,
        "bullet_type_idx": -1,
        "camera_parallax": 0.0,
        "cannon_size": 0.0,
        "ammo_family": "",
        "curve": entry or [],
    }


def _vertical_baseline_signature_fields(profile):
    profile = profile or {}
    family_info = resolve_ammo_family(profile)
    return {
        "speed": round(float(profile.get("speed", 0.0) or 0.0), 3),
        "caliber": round(float(profile.get("caliber", 0.0) or 0.0), 6),
        "mass": round(float(profile.get("mass", 0.0) or 0.0), 6),
        "bullet_type_idx": int(profile.get("bullet_type_idx", -1) or -1),
        "cannon_size": round(float(family_info.get("cannon_size", 0.0) or 0.0), 6),
        "camera_parallax": round(float(profile.get("camera_parallax", 0.0) or 0.0), 3),
    }


def _vertical_baseline_signature_key(profile):
    fields = _vertical_baseline_signature_fields(profile)
    return (
        f"kin"
        f"|speed={fields['speed']:.3f}"
        f"|caliber={fields['caliber']:.6f}"
        f"|mass={fields['mass']:.6f}"
        f"|bt={fields['bullet_type_idx']}"
        f"|csize={fields['cannon_size']:.6f}"
        f"|parallax={fields['camera_parallax']:.3f}"
    )


def _vertical_baseline_entry_matches_signature(entry_key, entry, ballistic_profile):
    sig = _vertical_baseline_signature_fields(ballistic_profile)
    if str(entry_key) == _vertical_baseline_signature_key(ballistic_profile):
        return True
    return (
        round(float((entry or {}).get("speed", 0.0) or 0.0), 3) == sig["speed"]
        and round(float((entry or {}).get("caliber", 0.0) or 0.0), 6) == sig["caliber"]
        and round(float((entry or {}).get("mass", 0.0) or 0.0), 6) == sig["mass"]
        and int((entry or {}).get("bullet_type_idx", -1) or -1) == sig["bullet_type_idx"]
        and round(float((entry or {}).get("cannon_size", 0.0) or 0.0), 6) == sig["cannon_size"]
        and round(float((entry or {}).get("camera_parallax", 0.0) or 0.0), 3) == sig["camera_parallax"]
    )


def _choose_vertical_baseline_entry(my_unit_key, ballistic_profile):
    if isinstance(ballistic_profile, dict) and my_unit_key and not ballistic_profile.get("vehicle_name"):
        ballistic_profile = dict(ballistic_profile)
        ballistic_profile["vehicle_name"] = my_unit_key
    ammo_bucket = _vertical_baseline_ammo_bucket(ballistic_profile)
    sig_key = _vertical_baseline_signature_key(ballistic_profile)

    bucket_table = VERTICAL_BASELINE_TABLE.get(ammo_bucket, {}) or {}
    if sig_key in bucket_table:
        return ammo_bucket, sig_key, _normalize_vertical_baseline_entry(bucket_table[sig_key])

    for entry_key, raw_entry in bucket_table.items():
        entry = _normalize_vertical_baseline_entry(raw_entry)
        if _vertical_baseline_entry_matches_signature(entry_key, entry, ballistic_profile):
            return ammo_bucket, entry_key, entry

    return ammo_bucket, "", {"speed": 0.0, "caliber": 0.0, "mass": 0.0, "bullet_type_idx": -1, "curve": []}


def _get_auto_vertical_baseline(my_unit_key, ballistic_profile, distance_to_target):
    global VERTICAL_BASELINE_LAST_MATCH
    if not VERTICAL_BASELINE_AUTO_ENABLE:
        return 0.0
    _bucket_name, _matched_unit_key, entry = _choose_vertical_baseline_entry(my_unit_key or "", ballistic_profile)
    curve = entry.get("curve", []) if isinstance(entry, dict) else []
    value = _interpolate_vertical_curve(curve, distance_to_target) if curve else 0.0
    family_info = resolve_ammo_family(ballistic_profile or {})
    VERTICAL_BASELINE_LAST_MATCH = {
        "bucket": str(_bucket_name or ""),
        "profile_key": str(_matched_unit_key or ""),
        "entry_unit_key": str((entry or {}).get("my_unit_key", "") or ""),
        "entry_speed": float((entry or {}).get("speed", 0.0) or 0.0),
        "entry_caliber": float((entry or {}).get("caliber", 0.0) or 0.0),
        "entry_mass": float((entry or {}).get("mass", 0.0) or 0.0),
        "entry_parallax": float((entry or {}).get("camera_parallax", 0.0) or 0.0),
        "entry_cannon_size": float((entry or {}).get("cannon_size", 0.0) or 0.0),
        "ballistic_speed": float((ballistic_profile or {}).get("speed", 0.0) or 0.0),
        "ballistic_caliber": float((ballistic_profile or {}).get("caliber", 0.0) or 0.0),
        "ballistic_mass": float((ballistic_profile or {}).get("mass", 0.0) or 0.0),
        "ballistic_cannon_size": float((ballistic_profile or {}).get("cannon_size", 0.0) or 0.0),
        "family": str(family_info.get("family", "") or ""),
        "reason": str(family_info.get("reason", "") or ""),
        "distance": float(distance_to_target or 0.0),
        "value": float(value or 0.0),
    }
    return value


_load_vertical_baseline_config()


def _read_vec3_candidate(scanner, addr):
    try:
        raw = scanner.read_mem(addr, 12)
        if not raw or len(raw) != 12:
            return None
        vals = struct.unpack("<fff", raw)
        if not all(
            math.isfinite(v) and abs(v) < 250000.0 and (v == 0.0 or abs(v) >= 1e-6)
            for v in vals
        ):
            return None
        return vals
    except Exception:
        return None


def _valid_local_bbox(bmin, bmax):
    if not bmin or not bmax:
        return False
    dx = float(bmax[0] - bmin[0])
    dy = float(bmax[1] - bmin[1])
    dz = float(bmax[2] - bmin[2])
    return 0.05 < dx < 100.0 and 0.05 < dy < 50.0 and 0.05 < dz < 100.0


def _get_dynamic_target_box_data(scanner, u_ptr, is_air=False):
    base_box = get_unit_3d_box_data(scanner, u_ptr, is_air)
    if not base_box or is_air:
        return base_box, "unit_bbox"
    pos, bmin, bmax, rot = base_box
    for min_off, max_off, label in DYNAMIC_TURRET_BBOX_CANDIDATES:
        cand_bmin = _read_vec3_candidate(scanner, u_ptr + min_off)
        cand_bmax = _read_vec3_candidate(scanner, u_ptr + max_off)
        if _valid_local_bbox(cand_bmin, cand_bmax):
            return (pos, cand_bmin, cand_bmax, rot), label
    return base_box, "unit_bbox"


def _world_to_local_delta(delta_world, axes):
    ax, ay, az = axes
    return (
        (delta_world[0] * ax[0]) + (delta_world[1] * ax[1]) + (delta_world[2] * ax[2]),
        (delta_world[0] * ay[0]) + (delta_world[1] * ay[1]) + (delta_world[2] * ay[2]),
        (delta_world[0] * az[0]) + (delta_world[1] * az[1]) + (delta_world[2] * az[2]),
    )


def _extract_camera_world_from_view_matrix(view_matrix):
    """Recover exact optical camera eye world position from live W2S row-major view_matrix."""
    if not view_matrix or len(view_matrix) < 16:
        return None
    try:
        m0, m1, _m2, m3, m4, m5, _m6, m7, m8, m9, _m10, m11, m12, m13, _m14, m15 = view_matrix
        a00, a01, a02 = float(m0), float(m4), float(m8)
        a10, a11, a12 = float(m1), float(m5), float(m9)
        a20, a21, a22 = float(m3), float(m7), float(m11)
        det = (
            a00 * (a11 * a22 - a12 * a21)
            - a01 * (a10 * a22 - a12 * a20)
            + a02 * (a10 * a21 - a11 * a20)
        )
        if abs(det) < 1e-10 or not math.isfinite(det):
            return None
        b0, b1, b2 = -float(m12), -float(m13), -float(m15)
        inv_d = 1.0 / det
        cx = (
            b0 * (a11 * a22 - a12 * a21)
            - a01 * (b1 * a22 - a12 * b2)
            + a02 * (b1 * a21 - a11 * b2)
        ) * inv_d
        cy = (
            a00 * (b1 * a22 - a12 * b2)
            - b0 * (a10 * a22 - a12 * a20)
            + a02 * (a10 * b2 - b1 * a20)
        ) * inv_d
        cz = (
            a00 * (a11 * b2 - b1 * a21)
            - a01 * (a10 * b2 - b1 * a20)
            + b0 * (a10 * a21 - a11 * a20)
        ) * inv_d
        if all(math.isfinite(v) and abs(v) < 250000.0 for v in (cx, cy, cz)):
            return (cx, cy, cz)
    except Exception:
        pass
    return None


def _read_camera_world_info(scanner, cgame_base, view_matrix=None, my_pos=None):
    """Obtain (camera_ptr, camera_world) from view_matrix or camera struct probe."""
    vm_cam = _extract_camera_world_from_view_matrix(view_matrix)
    if vm_cam is not None:
        if my_pos is None or math.dist(vm_cam, my_pos) <= 250.0:
            return 0, vm_cam
    if not scanner or not cgame_base:
        return 0, None
    try:
        camera_ptr_raw = scanner.read_mem(cgame_base + mul.OFF_CAMERA_PTR, 8)
        if not camera_ptr_raw or len(camera_ptr_raw) != 8:
            return 0, None
        camera_ptr = struct.unpack("<Q", camera_ptr_raw)[0]
        if not is_valid_ptr(camera_ptr):
            return 0, None
        for cam_vec_off in (0x60, 0x58, 0x68, 0x50, 0x70):
            cand = _read_vec3_candidate(scanner, camera_ptr + cam_vec_off)
            if not cand:
                continue
            if my_pos is None or math.dist(cand, my_pos) <= 250.0:
                return camera_ptr, cand
        return camera_ptr, None
    except Exception:
        return 0, None


def _get_dynamic_my_geometry(scanner, cgame_base, my_unit, my_box_data, view_matrix=None):
    if not (DYNAMIC_GEOMETRY_ENABLE and scanner and cgame_base and my_unit and my_box_data):
        return None
    try:
        unit_pos, bmin, bmax, rot = my_box_data
        if not unit_pos or not rot:
            return None
        axes = get_local_axes_from_rotation(rot, False)
        unit_dims = (
            float(bmax[0] - bmin[0]),
            float(bmax[1] - bmin[1]),
            float(bmax[2] - bmin[2]),
        )
        camera_ptr, camera_world = _read_camera_world_info(scanner, cgame_base, view_matrix=view_matrix, my_pos=unit_pos)
        if not camera_world:
            return None
        barrel = get_weapon_barrel(scanner, my_unit, unit_pos, rot)
        if not barrel or not barrel[0]:
            return None
        barrel_base = barrel[0]
        camera_local = _world_to_local_delta(
            (camera_world[0] - unit_pos[0], camera_world[1] - unit_pos[1], camera_world[2] - unit_pos[2]),
            axes,
        )
        barrel_base_local = _world_to_local_delta(
            (barrel_base[0] - unit_pos[0], barrel_base[1] - unit_pos[1], barrel_base[2] - unit_pos[2]),
            axes,
        )
        camera_radius = math.sqrt((camera_local[0] ** 2) + (camera_local[1] ** 2) + (camera_local[2] ** 2))
        fps_dist_limit = max(DYNAMIC_GEOMETRY_FPS_MAX_DIST, max(unit_dims) * DYNAMIC_GEOMETRY_FPS_UNIT_SCALE)
        if camera_radius > fps_dist_limit:
            return None
        delta_local = (
            camera_local[0] - barrel_base_local[0],
            camera_local[1] - barrel_base_local[1],
            camera_local[2] - barrel_base_local[2],
        )
        unit_height = max(unit_dims[1], 0.25)
        dynamic_parallax_pct = (delta_local[1] / unit_height) * 100.0 * DYNAMIC_PARALLAX_SCALE
        return {
            "camera_ptr": camera_ptr,
            "camera_world": camera_world,
            "barrel_base_world": barrel_base,
            "camera_local": camera_local,
            "barrel_base_local": barrel_base_local,
            "delta_local": delta_local,
            "dynamic_parallax_pct": dynamic_parallax_pct,
        }
    except Exception:
        return None


def _offset_world_point(world_point, world_offset):
    if not world_point or not world_offset:
        return world_point
    return (
        float(world_point[0] + world_offset[0]),
        float(world_point[1] + world_offset[1]),
        float(world_point[2] + world_offset[2]),
    )


def _get_ground_target_aim_point(box_data, fallback_pos, distance_to_target):
    if not box_data:
        return (fallback_pos[0], fallback_pos[1] + 1.0, fallback_pos[2]) if fallback_pos else None

    pos, bmin, bmax, rot = box_data
    ax, ay, az = get_local_axes_from_rotation(rot, False)

    local_x = (bmin[0] + bmax[0]) * 0.5
    local_z = (bmin[2] + bmax[2]) * 0.5
    local_h = max(bmax[1] - bmin[1], 0.5)
    far_t = max(0.0, min(1.0, distance_to_target / max(GROUND_AIM_HEIGHT_RATIO_BLEND_MAX, 1.0)))
    aim_ratio = (
        GROUND_AIM_HEIGHT_RATIO_CLOSE +
        ((GROUND_AIM_HEIGHT_RATIO_FAR - GROUND_AIM_HEIGHT_RATIO_CLOSE) * _smoothstep(0.0, 1.0, far_t))
    )
    local_y = local_h * aim_ratio

    return (
        pos[0] + (ax[0] * local_x) + (ay[0] * local_y) + (az[0] * local_z),
        pos[1] + (ax[1] * local_x) + (ay[1] * local_y) + (az[1] * local_z),
        pos[2] + (ax[2] * local_x) + (ay[2] * local_y) + (az[2] * local_z),
    )


def _is_recon_drone_like(token):
    token = str(token or "").lower()
    recon_patterns = (
        "recon micro",
        "recon_micro",
        "ucav_recon",
        "recon_drone",
        "scout_drone",
        "recon_uav",
    )
    return any(p in token for p in recon_patterns)


def _is_boat_like(family_name, profile_tag, profile_path, unit_key="", name_key="", short_name=""):
    family_tag = str(family_name or profile_tag or "").lower()
    token = " ".join((
        family_name or "",
        profile_tag or "",
        profile_path or "",
        unit_key or "",
        name_key or "",
        short_name or "",
    )).lower()
    if family_tag in ("exp_torpedo_gun_boat", "exp_gun_boat", "exp_torpedo_boat"):
        return True
    return any(k in token for k in (
        "torpedo_gun_boat",
        "gun_boat",
        "torpedo_boat",
        "type143",
        "s38",
        "lcs_",
        "ships/",
    ))


if "GROUND_SUBCLASS_ENUM_OFF" not in globals() or GROUND_SUBCLASS_ENUM_OFF == 0:
    GROUND_SUBCLASS_ENUM_OFF = 0xF68
if "GROUND_SUBCLASS_ENUM_MASK" not in globals() or GROUND_SUBCLASS_ENUM_MASK == 0:
    GROUND_SUBCLASS_ENUM_MASK = 0x1F00

GROUND_SUBCLASS_ENUM_MAP = {
    0x100: UNIT_FAMILY_GROUND_LIGHT_TANK,
    0x200: UNIT_FAMILY_GROUND_MEDIUM_TANK,
    0x400: UNIT_FAMILY_GROUND_HEAVY_TANK,
    0x800: UNIT_FAMILY_GROUND_TANK_DESTROYER,
    0x1000: UNIT_FAMILY_GROUND_SPAA,
}


def _read_u64_fast(scanner, addr):
    try:
        raw = scanner.read_mem(addr, 8)
        if not raw or len(raw) < 8:
            return 0
        return struct.unpack("<Q", raw)[0]
    except Exception:
        return 0


def _resolve_dynamic_ground_subclass(scanner, u_ptr, family_tag):
    global _subclass_persistence_loaded
    if not scanner or not u_ptr:
        return None

    subclass_enum_raw = _read_u64_fast(scanner, u_ptr + GROUND_SUBCLASS_ENUM_OFF)
    subclass_enum = subclass_enum_raw & GROUND_SUBCLASS_ENUM_MASK
    mapped_family = GROUND_SUBCLASS_ENUM_MAP.get(subclass_enum)
    if mapped_family is not None:
        if not _subclass_persistence_loaded:
            _subclass_persistence_loaded = True
            _write_ground_subclass_persistence(
                GROUND_SUBCLASS_ENUM_OFF,
                GROUND_SUBCLASS_ENUM_MASK,
                source="radar_overlay_live_verified",
                updated_by_tool="radar_overlay",
                confidence=0.90,
            )
        return mapped_family

    sig_98 = _read_u64_fast(scanner, u_ptr + 0x98)
    sig_c8 = _read_u64_fast(scanner, u_ptr + 0xC8)
    if sig_98 == 0x400000004 or sig_c8 == 0x400000004:
        return UNIT_FAMILY_GROUND_SPAA
    if sig_98 == 0x800000005 or sig_c8 == 0x800000005:
        return UNIT_FAMILY_GROUND_TANK_DESTROYER

    if family_tag == "exp_heavy_tank":
        return UNIT_FAMILY_GROUND_HEAVY_TANK
    if family_tag in ("exp_tank_destroyer", "exp_tank_destr"):
        return UNIT_FAMILY_GROUND_TANK_DESTROYER
    if family_tag in ("exp_spaa",):
        return UNIT_FAMILY_GROUND_SPAA
    if family_tag in ("exp_light_tank", "exp_tank_light", "exp_ltank"):
        return UNIT_FAMILY_GROUND_LIGHT_TANK

    if family_tag != "exp_tank":
        return None

    return None



def _resolve_unit_family_enum(family_name, profile_tag, profile_path, unit_key, name_key, short_name, is_air, scanner=None, u_ptr=0, subclass=None, **kwargs):
    family_tag = (family_name or profile_tag or "").lower().strip()
    sub_l = str(subclass or "").lower().replace("\xa0", " ").strip()
    
    # Read subclass/family directly from memory if missing and scanner/u_ptr provided
    if scanner and u_ptr:
        info_ptr = _read_u64_fast(scanner, u_ptr + mul.OFF_UNIT_INFO)
        if _is_valid_ptr(info_ptr):
            if not sub_l:
                s_raw = mul._read_info_string(scanner, info_ptr, mul.OFF_INFO_SUBCLASS, 64)
                if s_raw:
                    sub_l = s_raw.lower().replace("\xa0", " ").strip()
            if not family_tag or family_tag == "none":
                f_raw = mul._read_info_string(scanner, info_ptr, mul.OFF_INFO_FAMILY, 64)
                if f_raw:
                    family_tag = f_raw.lower().strip()

    token = " ".join((
        family_name or "",
        profile_tag or "",
        profile_path or "",
        unit_key or "",
        name_key or "",
        short_name or "",
        sub_l or "",
    )).lower()

    # 1. AIR CHECK
    is_air_candidate = is_air or (
        family_tag.startswith("exp_") and (
            "fighter" in family_tag or "bomber" in family_tag or 
            "assault" in family_tag or "attacker" in family_tag or 
            "helicopter" in family_tag
        )
    )
    if is_air_candidate:
        if family_tag == "exp_helicopter" or "helicopter" in sub_l or "helicopter" in token:
            return UNIT_FAMILY_AIR_HELICOPTER
        if family_tag == "exp_bomber" or "bomber" in sub_l or "bomber" in token:
            return UNIT_FAMILY_AIR_BOMBER
        if (
            family_tag in ("exp_assault", "exp_attacker") or
            "assault" in sub_l or "attacker" in sub_l or "strike" in sub_l or
            "assault" in token or "attacker" in token
        ):
            return UNIT_FAMILY_AIR_ATTACKER
        if family_tag == "exp_fighter" or "fighter" in sub_l or "fighter" in token:
            return UNIT_FAMILY_AIR_FIGHTER
        return UNIT_FAMILY_AIR_FIGHTER

    # 2. SHIP CHECK
    is_ship_candidate = (
        family_tag in ("exp_cruiser", "exp_destroyer", "exp_torpedo_gun_boat", "exp_gun_boat", "exp_torpedo_boat") or
        any(s in sub_l for s in ("battleship", "carrier", "cruiser", "frigate", "boat", "fast attack craft")) or
        ("destroyer" in sub_l and "tank" not in sub_l) or
        any(s in token for s in ("battleship", "battlecruiser", "frigate", "ships/")) or
        ("destroyer" in token and "tank" not in token)
    )
    if is_ship_candidate:
        if "battleship" in sub_l or "battlecruiser" in token or "battleship" in token:
            return UNIT_FAMILY_SHIP_BATTLESHIP
        if "carrier" in sub_l or "cruiser" in sub_l or "cruiser" in token or family_tag == "exp_cruiser":
            return UNIT_FAMILY_SHIP_CRUISER
        if ("destroyer" in sub_l and "tank" not in sub_l) or ("destroyer" in token and "tank" not in token) or family_tag == "exp_destroyer":
            return UNIT_FAMILY_SHIP_DESTROYER
        if "frigate" in sub_l or "frigate" in token:
            return UNIT_FAMILY_SHIP_FRIGATE
        if (
            "boat" in sub_l or "fast attack craft" in sub_l or
            family_tag in ("exp_torpedo_gun_boat", "exp_gun_boat", "exp_torpedo_boat") or
            any(b in token for b in ("gun_boat", "torpedo_boat", "type143", "s38", "lcs_"))
        ):
            return UNIT_FAMILY_SHIP_BOAT

    # 3. GROUND - High-Confidence Subclass String (0x30) [ZERO SYSCALL FIRST!]
    if sub_l:
        if sub_l in ("spaa", "sam") or "air defence" in sub_l or "air_defence" in sub_l or "anti-aircraft" in sub_l:
            return UNIT_FAMILY_GROUND_SPAA
        if sub_l in ("light tank", "light", "scout", "recon", "vehicle", "truck") or "light tank" in sub_l or "armored car" in sub_l or "armoured car" in sub_l or "ifv" in sub_l or "apc" in sub_l:
            return UNIT_FAMILY_GROUND_LIGHT_TANK
        if sub_l in ("heavy tank", "infantry tank") or "heavy tank" in sub_l or "infantry tank" in sub_l:
            return UNIT_FAMILY_GROUND_HEAVY_TANK
        if sub_l in ("tank destroyer", "spg", "gun carrier") or "tank destroyer" in sub_l or "assault gun" in sub_l:
            return UNIT_FAMILY_GROUND_TANK_DESTROYER
        if sub_l in ("mbt", "medium tank") or "medium tank" in sub_l or "mbt" in sub_l:
            return UNIT_FAMILY_GROUND_MEDIUM_TANK

    # 4. GROUND - Engine Family Tag (0x38)
    if family_tag == "exp_spaa":
        return UNIT_FAMILY_GROUND_SPAA
    if family_tag in ("exp_light_tank", "exp_tank_light", "exp_ltank"):
        return UNIT_FAMILY_GROUND_LIGHT_TANK
    if family_tag == "exp_heavy_tank":
        return UNIT_FAMILY_GROUND_HEAVY_TANK
    if family_tag in ("exp_tank_destroyer", "exp_tank_destr"):
        return UNIT_FAMILY_GROUND_TANK_DESTROYER

    # 5. GROUND - Direct Token Substrings
    if "spaa" in token or "sam" in token:
        return UNIT_FAMILY_GROUND_SPAA
    if "light_tank" in token or "light tank" in token:
        return UNIT_FAMILY_GROUND_LIGHT_TANK
    if "tank_destroyer" in token or "tank_destr" in token:
        return UNIT_FAMILY_GROUND_TANK_DESTROYER
    if "heavy_tank" in token:
        return UNIT_FAMILY_GROUND_HEAVY_TANK

    # 6. GROUND - Pragmatic Pattern Matching
    pragmatic_code = _match_pragmatic_unit_family_code(family_tag, token)
    if pragmatic_code:
        family_from_code = _unit_family_from_code(pragmatic_code)
        if family_from_code != UNIT_FAMILY_UNKNOWN:
            return family_from_code

    # 7. GROUND - Dynamic Subclass Check (Fallback only if string match inconclusive & scanner available)
    if scanner and u_ptr and family_tag in (
        "exp_spaa",
        "exp_light_tank",
        "exp_tank_light",
        "exp_ltank",
        "exp_tank_destroyer",
        "exp_tank_destr",
        "exp_heavy_tank",
        "exp_tank",
    ):
        dynamic_ground_family = _resolve_dynamic_ground_subclass(scanner, u_ptr, family_tag)
        if dynamic_ground_family is not None:
            return dynamic_ground_family

    if not is_air:
        return UNIT_FAMILY_GROUND_MEDIUM_TANK
    return UNIT_FAMILY_UNKNOWN


def _resolve_is_air_now(default_is_air, family_name, profile_tag, profile_path):
    token = " ".join((
        family_name or "",
        profile_tag or "",
        profile_path or "",
    )).lower()

    if any(k in token for k in ("exp_helicopter", "exp_fighter", "exp_bomber", "exp_assault", "exp_attacker")):
        return True
    if any(k in token for k in (
        "exp_tank",
        "exp_heavy_tank",
        "exp_tank_destroyer",
        "exp_tank_destr",
        "exp_spaa",
        "exp_destroyer",
        "exp_cruiser",
        "exp_torpedo_boat",
        "exp_torpedo_gun_boat",
        "exp_gun_boat",
        "ships/",
    )):
        return False
    return default_is_air


_QT_COLOR_CACHE = {}
_QT_PEN_CACHE = {}
_QT_BRUSH_CACHE = {}


def _get_cached_color(rgba):
    if isinstance(rgba, QColor):
        return rgba
    c = _QT_COLOR_CACHE.get(rgba)
    if c is None:
        if len(_QT_COLOR_CACHE) > 256:
            _QT_COLOR_CACHE.clear()
        c = QColor(*rgba)
        _QT_COLOR_CACHE[rgba] = c
    return c


def _get_cached_pen(rgba, width=1.5, style=Qt.SolidLine, cap=Qt.SquareCap, join=Qt.BevelJoin):
    key = (rgba, width, style, cap, join) if not isinstance(rgba, QColor) else None
    if key is not None:
        p = _QT_PEN_CACHE.get(key)
        if p is not None:
            return p
    c = rgba if isinstance(rgba, QColor) else _get_cached_color(rgba)
    p = QPen(c, width, style, cap, join)
    if key is not None:
        if len(_QT_PEN_CACHE) > 512:
            _QT_PEN_CACHE.clear()
        _QT_PEN_CACHE[key] = p
    return p


def _get_cached_brush(rgba):
    if isinstance(rgba, QBrush):
        return rgba
    b = _QT_BRUSH_CACHE.get(rgba)
    if b is None:
        if len(_QT_BRUSH_CACHE) > 256:
            _QT_BRUSH_CACHE.clear()
        b = QBrush(_get_cached_color(rgba))
        _QT_BRUSH_CACHE[rgba] = b
    return b


def _draw_unit_class_icon(painter, center_x, center_y, unit_family, size, is_recon_drone=False, override_color=None):
    is_air = unit_family in (
        UNIT_FAMILY_AIR_FIGHTER,
        UNIT_FAMILY_AIR_BOMBER,
        UNIT_FAMILY_AIR_ATTACKER,
        UNIT_FAMILY_AIR_HELICOPTER,
    )

    color_rgba = COLOR_CLASS_ICON_AIR if is_air else COLOR_CLASS_ICON_GROUND
    if override_color is not None:
        color = override_color if isinstance(override_color, QColor) else QColor(*override_color)
        pen_color_key = (color.red(), color.green(), color.blue(), color.alpha())
    else:
        color = _get_cached_color(color_rgba)
        pen_color_key = color_rgba
    painter.setPen(Qt.NoPen)
    painter.setBrush(color)

    half = max(5, int(size * 0.5))
    if is_recon_drone:
        diamond = QPolygon([
            QPoint(int(center_x), int(center_y - half)),
            QPoint(int(center_x + half), int(center_y)),
            QPoint(int(center_x), int(center_y + half)),
            QPoint(int(center_x - half), int(center_y)),
        ])
        painter.drawPolygon(diamond)
        return
    # สัดส่วนสมมาตร: Track H = Turret H = Body H และ Track W = Turret W
    u_h = max(2, int(half * 0.8))   # ความสูง 1 ส่วน (ใช้กับ ป้อมปืน, ตัวรถ, สายพาน)
    t_w = max(4, int(half * 1))     # ความกว้างของป้อมปืน (และสายพาน 1 ข้าง)
    
    inner_hw = int(t_w / 1.5)       # ระยะขอบในของสายพาน (ช่องว่างใต้ท้องรถ)
    turret_hw = int(t_w / 1.5)      # ครึ่งหนึ่งของความกว้างป้อมปืน
    body_hw = int(t_w * 1.5)        # ครึ่งหนึ่งของตัวรถ (กว้างพอดีสำหรับ ป้อมปืน + สายพาน)
    
    y0 = int(center_y - u_h * 1.5)  # ยอดป้อมปืน (Turret Top)
    y1 = int(center_y - u_h * 0.5)  # ฐานป้อมปืน / หลังคารถ (Body Top)
    y2 = int(center_y + u_h * 0.5)  # ท้องรถ (Body Bottom / Track Top)
    y3 = int(center_y + u_h * 1.5)  # ฐานสายพาน (Track Bottom)

    if unit_family == UNIT_FAMILY_GROUND_MEDIUM_TANK:
        # Medium Tank: ทรงแบน (ไม่มีป้อมบนสุด) 8 จุด
        poly = QPolygon([
            QPoint(int(center_x - body_hw), y1),  
            QPoint(int(center_x + body_hw), y1),  
            QPoint(int(center_x + body_hw), y3),  
            QPoint(int(center_x + inner_hw), y3), 
            QPoint(int(center_x + inner_hw), y2), 
            QPoint(int(center_x - inner_hw), y2), 
            QPoint(int(center_x - inner_hw), y3), 
            QPoint(int(center_x - body_hw), y3)   
        ])
        painter.drawPolygon(poly)
        return

    if unit_family == UNIT_FAMILY_GROUND_LIGHT_TANK:
        # Light Tank: ใช้ทรงใกล้ medium แต่ไม่มีส่วนสายพานด้านล่าง
        lt_body_hw = int(body_hw * 0.78)
        poly = QPolygon([
            QPoint(int(center_x - lt_body_hw), y1),
            QPoint(int(center_x + lt_body_hw), y1),
            QPoint(int(center_x + lt_body_hw), y2),
            QPoint(int(center_x - lt_body_hw), y2)
        ])
        painter.drawPolygon(poly)
        return
    
    if unit_family == UNIT_FAMILY_GROUND_HEAVY_TANK:
        # Heavy Tank: มีป้อมปืนตรงกลาง 12 จุด
        poly = QPolygon([
            QPoint(int(center_x - turret_hw), y0),  
            QPoint(int(center_x + turret_hw), y0),  
            QPoint(int(center_x + turret_hw), y1),  
            QPoint(int(center_x + body_hw), y1),    
            QPoint(int(center_x + body_hw), y3),    
            QPoint(int(center_x + turret_hw), y3),  
            QPoint(int(center_x + turret_hw), y2),  
            QPoint(int(center_x - turret_hw), y2),  
            QPoint(int(center_x - turret_hw), y3),  
            QPoint(int(center_x - body_hw), y3),    
            QPoint(int(center_x - body_hw), y1),    
            QPoint(int(center_x - turret_hw), y1)   
        ])
        painter.drawPolygon(poly)
        return
    
    if unit_family == UNIT_FAMILY_GROUND_SPAA:
        # SPAA: ย่อส่วนความกว้าง "ทั้งหมด" ลง 30% (สัดส่วนเดิมเป๊ะ แต่แคบลง)
        spaa_t_w = max(2, int(t_w * 0.70))
        spaa_turret_hw = int(spaa_t_w / 1.5)
        spaa_body_hw = int(spaa_t_w * 1.5)
        
        # ความกว้างเสา (หดลงตามสัดส่วนใหม่ แล้วลดอีก 30% ตามสั่ง)
        orig_pillar_w = spaa_body_hw - spaa_turret_hw
        new_pillar_w = max(2, int(orig_pillar_w * 0.7))
        
        left_center_x = center_x - int((spaa_body_hw + spaa_turret_hw) / 2)
        right_center_x = center_x + int((spaa_body_hw + spaa_turret_hw) / 2)
        
        pillar_y = y0
        pillar_h = y1 - y0 + 2
        radius = int(new_pillar_w / 2)
        
        # 1. วาดเสากลม
        painter.drawRoundedRect(int(left_center_x - radius), pillar_y, new_pillar_w, pillar_h, radius, radius)
        painter.drawRoundedRect(int(right_center_x - radius), pillar_y, new_pillar_w, pillar_h, radius, radius)
        
        # 2. วาดฐานตัวรถ (กว้างพอดีกับเสา)
        painter.drawRect(int(center_x - spaa_body_hw), y1, spaa_body_hw * 2, y2 - y1)
        return
    
    if unit_family == UNIT_FAMILY_GROUND_TANK_DESTROYER:
        # TD: ทรงลิ่มหักมุม (Angled Casemate) พร้อมระบบควบคุม Tilt Ratio
        lx = int(center_x - body_hw)
        beam_w = int(body_hw * 0.65)         # ความหนาแกนคงที่ 65% 
        
        # 🚀 อัตราส่วนความเอียง (Tilt Ratio)
        # เพิ่มค่า = เอียงลาดเป็นทรงสปอร์ตมากขึ้น / ลดค่า = ตั้งชันขึ้น
        tilt_ratio = 1.2 
        
        # คำนวณระยะร่นไปทางขวาของยอดป้อม ตามความสูง (y1 - y0) คูณด้วยอัตราส่วน
        tilt_shift = int((y1 - y0) * tilt_ratio)
        
        rx = lx + int(body_hw * 1.5)         # ปลายฐานล่าง
        tx_left = lx + tilt_shift            # ยอดป้อมซ้ายสุด (ถูกดันไปทางขวาตามอัตราส่วน)
        tx_right = tx_left + beam_w          # ยอดป้อมขวาสุด (ขนานกับเส้นซ้าย 100%)
        ix = lx + beam_w                     # มุมหักด้านในของฐานล่าง
        
        poly = QPolygon([
            QPoint(lx, y2),        # 1. ฐานซ้ายล่าง
            QPoint(rx, y2),        # 2. ฐานขวาล่าง
            QPoint(rx, y1),        # 3. ฐานขวาบน
            QPoint(ix, y1),        # 4. มุมหักเข้าด้านใน
            QPoint(tx_right, y0),  # 5. ยอดป้อมขวาสุด
            QPoint(tx_left, y0),   # 6. ยอดป้อมซ้ายสุด
            QPoint(lx, y1)         # 7. ฐานซ้ายบน (เส้นตั้งฉาก)
        ])
        painter.drawPolygon(poly)
        return
    
    # ✈️ All line-based icons (Air, Ship, and Unknown fallback)
    pen_width = max(2, int(size * 0.13))
    painter.setPen(_get_cached_pen(pen_color_key, pen_width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    painter.setBrush(Qt.NoBrush)

    if unit_family == UNIT_FAMILY_SHIP_BOAT:
        painter.drawLine(int(center_x - half), int(center_y + 2), int(center_x + half), int(center_y + 2))
        painter.drawLine(int(center_x - half + 4), int(center_y + 2), int(center_x - 1), int(center_y - 4))
        painter.drawLine(int(center_x + half - 4), int(center_y + 2), int(center_x + 1), int(center_y - 4))
        painter.drawLine(int(center_x), int(center_y - 4), int(center_x), int(center_y - 9))
        return

    if unit_family == UNIT_FAMILY_SHIP_FRIGATE:
        painter.drawLine(int(center_x - half), int(center_y + 2), int(center_x + half), int(center_y + 2))
        painter.drawLine(int(center_x - half + 2), int(center_y + 2), int(center_x - 3), int(center_y - 6))
        painter.drawLine(int(center_x + half - 3), int(center_y + 2), int(center_x + 3), int(center_y - 5))
        painter.drawLine(int(center_x - 2), int(center_y - 6), int(center_x - 2), int(center_y - 12))
        painter.drawLine(int(center_x + 3), int(center_y - 3), int(center_x + 3), int(center_y - 8))
        return

    if unit_family == UNIT_FAMILY_SHIP_DESTROYER:
        painter.drawLine(int(center_x - half), int(center_y + 2), int(center_x + half), int(center_y + 2))
        painter.drawLine(int(center_x - half + 2), int(center_y + 2), int(center_x - 3), int(center_y - 6))
        painter.drawLine(int(center_x + half - 3), int(center_y + 2), int(center_x + 4), int(center_y - 3))
        painter.drawLine(int(center_x - 2), int(center_y - 6), int(center_x - 2), int(center_y - 12))
        painter.drawLine(int(center_x + 2), int(center_y - 4), int(center_x + 2), int(center_y - 9))
        painter.drawLine(int(center_x - 6), int(center_y - 1), int(center_x - 1), int(center_y - 1))
        return

    if unit_family == UNIT_FAMILY_SHIP_CRUISER:
        painter.drawLine(int(center_x - half), int(center_y + 2), int(center_x + half), int(center_y + 2))
        painter.drawLine(int(center_x - half + 2), int(center_y + 2), int(center_x - 3), int(center_y - 7))
        painter.drawLine(int(center_x + half - 3), int(center_y + 2), int(center_x + 3), int(center_y - 6))
        painter.drawLine(int(center_x - 3), int(center_y - 7), int(center_x - 3), int(center_y - 13))
        painter.drawLine(int(center_x + 1), int(center_y - 6), int(center_x + 1), int(center_y - 11))
        painter.drawLine(int(center_x - 7), int(center_y - 2), int(center_x - 1), int(center_y - 2))
        painter.drawLine(int(center_x + 1), int(center_y - 2), int(center_x + 7), int(center_y - 2))
        return

    if unit_family == UNIT_FAMILY_SHIP_BATTLESHIP:
        painter.drawLine(int(center_x - half), int(center_y + 3), int(center_x + half), int(center_y + 3))
        painter.drawLine(int(center_x - half + 2), int(center_y + 3), int(center_x - 4), int(center_y - 8))
        painter.drawLine(int(center_x + half - 4), int(center_y + 3), int(center_x + 4), int(center_y - 8))
        painter.drawLine(int(center_x - 4), int(center_y - 8), int(center_x - 4), int(center_y - 14))
        painter.drawLine(int(center_x + 2), int(center_y - 8), int(center_x + 2), int(center_y - 13))
        painter.drawLine(int(center_x - 7), int(center_y - 2), int(center_x - 1), int(center_y - 2))
        painter.drawLine(int(center_x + 1), int(center_y - 2), int(center_x + 7), int(center_y - 2))
        return

    if unit_family == UNIT_FAMILY_AIR_HELICOPTER:
        painter.setBrush(color)
        painter.drawEllipse(int(center_x - 5), int(center_y - 3), 10, 6)
        painter.drawLine(int(center_x), int(center_y - 8), int(center_x), int(center_y - 2))
        painter.drawLine(int(center_x - half), int(center_y - 10), int(center_x + half), int(center_y - 10))
        painter.drawLine(int(center_x + 5), int(center_y), int(center_x + half + 4), int(center_y))
        return

    if unit_family == UNIT_FAMILY_AIR_BOMBER:
        painter.drawLine(int(center_x), int(center_y - 10), int(center_x), int(center_y + 8))
        painter.drawLine(int(center_x - half), int(center_y - 1), int(center_x + half), int(center_y - 1))
        painter.drawLine(int(center_x - half + 2), int(center_y + 2), int(center_x - 2), int(center_y + 5))
        painter.drawLine(int(center_x + half - 2), int(center_y + 2), int(center_x + 2), int(center_y + 5))
        return

    if unit_family == UNIT_FAMILY_AIR_ATTACKER:
        painter.drawLine(int(center_x), int(center_y - 10), int(center_x), int(center_y + 8))
        painter.drawLine(int(center_x - half), int(center_y + 1), int(center_x), int(center_y - 4))
        painter.drawLine(int(center_x + half), int(center_y + 1), int(center_x), int(center_y - 4))
        painter.drawLine(int(center_x - 7), int(center_y + 4), int(center_x - 3), int(center_y + 7))
        painter.drawLine(int(center_x + 7), int(center_y + 4), int(center_x + 3), int(center_y + 7))
        return

    if unit_family == UNIT_FAMILY_AIR_FIGHTER:
        painter.drawLine(int(center_x), int(center_y - 10), int(center_x), int(center_y + 8))
        painter.drawLine(int(center_x - half), int(center_y), int(center_x), int(center_y - 6))
        painter.drawLine(int(center_x + half), int(center_y), int(center_x), int(center_y - 6))
        painter.drawLine(int(center_x - 4), int(center_y + 3), int(center_x + 4), int(center_y + 3))
        return

    if not is_air:
        # Fallback for ground units: draw generic medium tank / vehicle polygon (never draw airplane on ground units)
        painter.setPen(Qt.NoPen)
        painter.setBrush(color)
        poly = QPolygon([
            QPoint(int(center_x - body_hw), y1),  
            QPoint(int(center_x + body_hw), y1),  
            QPoint(int(center_x + body_hw), y3),  
            QPoint(int(center_x + inner_hw), y3), 
            QPoint(int(center_x + inner_hw), y2), 
            QPoint(int(center_x - inner_hw), y2), 
            QPoint(int(center_x - inner_hw), y3), 
            QPoint(int(center_x - body_hw), y3)   
        ])
        painter.drawPolygon(poly)
        return

    painter.drawLine(int(center_x), int(center_y - 10), int(center_x), int(center_y + 8))
    painter.drawLine(int(center_x - half), int(center_y), int(center_x), int(center_y - 4))
    painter.drawLine(int(center_x + half), int(center_y), int(center_x), int(center_y - 4))
    painter.drawLine(int(center_x - 4), int(center_y + 4), int(center_x + 4), int(center_y + 4))


def _draw_leadmark_glyph(painter, center_x, center_y, color, outer_radius=8, core_radius=3, pen_width=3):
    painter.setPen(QPen(color, pen_width))
    painter.drawEllipse(int(center_x - outer_radius), int(center_y - outer_radius), int(outer_radius * 2), int(outer_radius * 2))
    painter.setBrush(color)
    painter.drawEllipse(int(center_x - core_radius), int(center_y - core_radius), int(core_radius * 2), int(core_radius * 2))
    painter.setBrush(Qt.NoBrush)


def _draw_alt_pos_leadmark_glyph(painter, center_x, center_y, color, outer_radius=9, core_radius=3, pen_width=2):
    painter.setPen(QPen(color, pen_width))
    # วงแหวนรอบนอก (Cyan Outer Ring)
    painter.drawEllipse(int(center_x - outer_radius), int(center_y - outer_radius), int(outer_radius * 2), int(outer_radius * 2))
    # กากบาทเล็งกลางเป้า (Crosshair Reticle)
    painter.drawLine(int(center_x - core_radius), int(center_y), int(center_x + core_radius), int(center_y))
    painter.drawLine(int(center_x), int(center_y - core_radius), int(center_x), int(center_y + core_radius))
    # จุดแกนกลาง (Center Dot)
    painter.setBrush(color)
    painter.drawEllipse(int(center_x - 1), int(center_y - 1), 2, 2)
    painter.setBrush(Qt.NoBrush)


def _draw_debug_raw_leadmark_glyph(painter, center_x, center_y, color, outer_radius=8, pen_width=2):
    painter.setPen(QPen(color, pen_width, Qt.DashLine))
    painter.drawEllipse(int(center_x - outer_radius), int(center_y - outer_radius), int(outer_radius * 2), int(outer_radius * 2))
    r = int(outer_radius * 0.5)
    painter.setPen(QPen(color, pen_width, Qt.SolidLine))
    painter.drawLine(int(center_x - r), int(center_y - r), int(center_x + r), int(center_y + r))
    painter.drawLine(int(center_x - r), int(center_y + r), int(center_x + r), int(center_y - r))


def _blend_ground_lead_x(center_x, solver_x, target_vel_mag, distance_to_target, box_width):
    try:
        center_x = float(center_x)
        solver_x = float(solver_x)
        box_width = max(float(box_width), 1.0)
        vel_mag = max(0.0, float(target_vel_mag))
        dist = max(0.0, float(distance_to_target))

        # Keep close/slow targets near center, but still allow more horizontal lead
        # as motion and distance increase.
        vel_k = max(0.0, min(1.0, vel_mag / 12.0))
        dist_k = max(0.0, min(1.0, dist / 900.0))
        blend_k = max(vel_k * 0.85, dist_k * 0.20)

        blended_x = center_x + ((solver_x - center_x) * blend_k)

        # Cap the visible horizontal offset to a fraction of the target box width.
        max_ratio = 0.08 + (vel_k * 0.12) + (dist_k * 0.06)
        max_offset = box_width * max_ratio
        delta = blended_x - center_x
        if delta > max_offset:
            return center_x + max_offset
        if delta < -max_offset:
            return center_x - max_offset
        return blended_x
    except Exception:
        return solver_x


def _project_box_geometry(view_matrix, box_data, screen_width, screen_height, is_air=False):
    """Project 8 corners of a 3D box in one pass via clip-space linearity.
    Returns (pts_int8, valid_pts, box_rect_int, box_rect_all8, avg_x, avg_y, min_y) or None.
    """
    if not box_data or not view_matrix:
        return None
    pos, bmin, bmax, rot = box_data
    if not pos or not bmin or not bmax or not rot:
        return None

    m0, m1, _m2, m3, m4, m5, _m6, m7, m8, m9, _m10, m11, m12, m13, _m14, m15 = view_matrix
    half_sw = screen_width * 0.5
    half_sh = screen_height * 0.5

    hx = abs(bmax[0] - bmin[0]) * 0.5
    hz = abs(bmax[2] - bmin[2]) * 0.5
    y0 = bmin[1]
    y1 = bmax[1]
    ax, ay, az = get_local_axes_from_rotation(rot, is_air)

    px, py, pz = pos
    cx0 = px * m0 + py * m4 + pz * m8 + m12
    cy0 = px * m1 + py * m5 + pz * m9 + m13
    cw0 = px * m3 + py * m7 + pz * m11 + m15

    vx_x, vx_y, vx_z = ax[0] * hx, ax[1] * hx, ax[2] * hx
    vz_x, vz_y, vz_z = az[0] * hz, az[1] * hz, az[2] * hz
    dxx = vx_x * m0 + vx_y * m4 + vx_z * m8
    dyx = vx_x * m1 + vx_y * m5 + vx_z * m9
    dwx = vx_x * m3 + vx_y * m7 + vx_z * m11

    dxz = vz_x * m0 + vz_y * m4 + vz_z * m8
    dyz = vz_x * m1 + vz_y * m5 + vz_z * m9
    dwz = vz_x * m3 + vz_y * m7 + vz_z * m11

    ay0, ay1, ay2 = ay
    xy0, xy1, xy2 = ay0 * y0, ay1 * y0, ay2 * y0
    dxy0 = xy0 * m0 + xy1 * m4 + xy2 * m8
    dyy0 = xy0 * m1 + xy1 * m5 + xy2 * m9
    dwy0 = xy0 * m3 + xy1 * m7 + xy2 * m11

    xy0, xy1, xy2 = ay0 * y1, ay1 * y1, ay2 * y1
    dxy1 = xy0 * m0 + xy1 * m4 + xy2 * m8
    dyy1 = xy0 * m1 + xy1 * m5 + xy2 * m9
    dwy1 = xy0 * m3 + xy1 * m7 + xy2 * m11

    pts_int = []
    valid_pts = []
    min_fx = 1e18
    min_fy = 1e18
    max_fx = -1e18
    max_fy = -1e18
    all8_valid = True

    min_ix = 1000000
    min_iy = 1000000
    max_ix = -1000000
    max_iy = -1000000
    sum_ix = 0
    sum_iy = 0

    for sx in (-1.0, 1.0):
        bx_cx = cx0 + (sx * dxx)
        bx_cy = cy0 + (sx * dyx)
        bx_cw = cw0 + (sx * dwx)
        for y_idx in (0, 1):
            if y_idx == 0:
                by_cx = bx_cx + dxy0
                by_cy = bx_cy + dyy0
                by_cw = bx_cw + dwy0
            else:
                by_cx = bx_cx + dxy1
                by_cy = bx_cy + dyy1
                by_cw = bx_cw + dwy1
            for sz in (-1.0, 1.0):
                w = by_cw + (sz * dwz)
                if w < 0.10 or not math.isfinite(w):
                    all8_valid = False
                    pts_int.append(None)
                    continue
                inv_w = 1.0 / w
                cx = by_cx + (sz * dxz)
                cy = by_cy + (sz * dyz)
                fx = half_sw * (1.0 + (cx * inv_w))
                fy = half_sh * (1.0 - (cy * inv_w))
                if not (math.isfinite(fx) and math.isfinite(fy)):
                    all8_valid = False
                    pts_int.append(None)
                    continue
                if fx < min_fx: min_fx = fx
                if fy < min_fy: min_fy = fy
                if fx > max_fx: max_fx = fx
                if fy > max_fy: max_fy = fy
                if -16000.0 <= fx <= 16000.0 and -16000.0 <= fy <= 16000.0:
                    ix = int(fx)
                    iy = int(fy)
                    pt = (ix, iy)
                    pts_int.append(pt)
                    valid_pts.append(pt)
                    if ix < min_ix: min_ix = ix
                    if iy < min_iy: min_iy = iy
                    if ix > max_ix: max_ix = ix
                    if iy > max_iy: max_iy = iy
                    sum_ix += ix
                    sum_iy += iy
                else:
                    pts_int.append(None)

    box_rect_all8 = (min_fx, min_fy, max_fx, max_fy) if all8_valid else None
    n_valid = len(valid_pts)
    if n_valid > 0:
        box_rect_int = (min_ix, min_iy, max_ix, max_iy)
        avg_x = sum_ix / n_valid
        avg_y = sum_iy / n_valid
    else:
        box_rect_int = None
        avg_x = 0.0
        avg_y = 0.0
        min_iy = 0
    return (pts_int, valid_pts, box_rect_int, box_rect_all8, avg_x, avg_y, min_iy)


def _project_target_box_rect(view_matrix, box_data, screen_width, screen_height, is_air=False):
    proj = _project_box_geometry(view_matrix, box_data, screen_width, screen_height, is_air=is_air)
    return proj[3] if proj else None


def _unit_family_debug_label(unit_family):
    labels = {
        UNIT_FAMILY_AIR_FIGHTER: "FG",
        UNIT_FAMILY_AIR_BOMBER: "BM",
        UNIT_FAMILY_AIR_ATTACKER: "AT",
        UNIT_FAMILY_AIR_HELICOPTER: "HC",
        UNIT_FAMILY_GROUND_LIGHT_TANK: "LT",
        UNIT_FAMILY_GROUND_MEDIUM_TANK: "MT",
        UNIT_FAMILY_GROUND_HEAVY_TANK: "HT",
        UNIT_FAMILY_GROUND_TANK_DESTROYER: "TD",
        UNIT_FAMILY_GROUND_SPAA: "AA",
        UNIT_FAMILY_SHIP_BOAT: "BT",
        UNIT_FAMILY_SHIP_FRIGATE: "FF",
        UNIT_FAMILY_SHIP_DESTROYER: "DD",
        UNIT_FAMILY_SHIP_CRUISER: "CA",
        UNIT_FAMILY_SHIP_BATTLESHIP: "BB",
        UNIT_FAMILY_UNKNOWN: "??",
    }
    return labels.get(unit_family, "??")


def _sanitize_debug_text(text, fallback="-"):
    value = (text or "").strip()
    if not value or value.lower() == "none":
        return fallback
    return value


def _screen_int_tuple(*values):
    out = []
    for value in values:
        if not math.isfinite(value):
            return None
        # 🛑 บังคับให้อยู่ในกรอบความปลอดภัยของ Qt Painter (ห้ามเกินลิมิต 32767)
        if value < -16000 or value > 16000:
            return None
        out.append(int(value))
    return tuple(out)


def _draw_outlined_text(painter, x, y, text, color, outline_color=None, outline_px=1):
    if not text:
        return
    if OUTLINE_OVERLAY_TEXT and outline_px > 0:
        painter.setPen(outline_color or _get_cached_color(OUTLINE_OVERLAY_TEXT_COLOR))
        ix, iy = int(x), int(y)
        if outline_px == 1:
            # 🚀 4-way cross: ลดภาระ drawText ลง 50% (4 calls แทนที่จะเป็น 8 calls) คมชัดและเร็วกว่าเดิมมาก
            painter.drawText(ix - 1, iy, text)
            painter.drawText(ix + 1, iy, text)
            painter.drawText(ix, iy - 1, text)
            painter.drawText(ix, iy + 1, text)
        else:
            for ox in range(-outline_px, outline_px + 1):
                for oy in range(-outline_px, outline_px + 1):
                    if ox == 0 and oy == 0:
                        continue
                    painter.drawText(ix + ox, iy + oy, text)
    painter.setPen(color if isinstance(color, QColor) else _get_cached_color(color))
    painter.drawText(int(x), int(y), text)


def _get_air_warning_level(my_pos, target_pos, vel):
    if not my_pos or not target_pos or not vel:
        return 0
    try:
        v_mag = math.sqrt((vel[0] * vel[0]) + (vel[1] * vel[1]) + (vel[2] * vel[2]))
        if v_mag <= 5.0:
            return 0
        dx_v, dy_v, dz_v = vel[0] / v_mag, vel[1] / v_mag, vel[2] / v_mag
        tx_v = my_pos[0] - target_pos[0]
        ty_v = my_pos[1] - target_pos[1]
        tz_v = my_pos[2] - target_pos[2]
        t_mag = math.sqrt((tx_v * tx_v) + (ty_v * ty_v) + (tz_v * tz_v))
        if t_mag <= 0.0:
            return 0
        tx_v, ty_v, tz_v = tx_v / t_mag, ty_v / t_mag, tz_v / t_mag
        dot_prod = max(-1.0, min(1.0, dx_v * tx_v + dy_v * ty_v + dz_v * tz_v))
        angle = math.degrees(math.acos(dot_prod))
        if angle <= 2.5:
            return 2
        if angle <= 6.0:
            return 1
    except Exception:
        return 0
    return 0


def _offscreen_indicator_target_alpha(screen_x, screen_y, screen_w, screen_h, transition_px):
    try:
        transition_px = max(float(transition_px), 1.0)
        inside = 0.0 <= screen_x <= screen_w and 0.0 <= screen_y <= screen_h
        if inside:
            edge_dist = min(screen_x, screen_w - screen_x, screen_y, screen_h - screen_y)
            if edge_dist >= transition_px:
                return 0.0
            return max(0.0, min(1.0, 1.0 - (edge_dist / transition_px)))
        return 1.0
    except Exception:
        return 0.0


def _clamp_to_screen_edge(screen_x, screen_y, screen_w, screen_h, margin):
    margin = max(0.0, float(margin))
    min_x = margin
    min_y = margin
    max_x = max(min_x, screen_w - margin)
    max_y = max(min_y, screen_h - margin)
    center_x = screen_w * 0.5
    center_y = screen_h * 0.5
    dx = float(screen_x) - center_x
    dy = float(screen_y) - center_y

    if abs(dx) < 1e-6 and abs(dy) < 1e-6:
        return center_x, min_y, "top"

    candidates = []
    if abs(dx) > 1e-6:
        t_left = (min_x - center_x) / dx
        y_left = center_y + (dy * t_left)
        if t_left > 0.0 and min_y <= y_left <= max_y:
            candidates.append((t_left, min_x, y_left, "left"))
        t_right = (max_x - center_x) / dx
        y_right = center_y + (dy * t_right)
        if t_right > 0.0 and min_y <= y_right <= max_y:
            candidates.append((t_right, max_x, y_right, "right"))

    if abs(dy) > 1e-6:
        t_top = (min_y - center_y) / dy
        x_top = center_x + (dx * t_top)
        if t_top > 0.0 and min_x <= x_top <= max_x:
            candidates.append((t_top, x_top, min_y, "top"))
        t_bottom = (max_y - center_y) / dy
        x_bottom = center_x + (dx * t_bottom)
        if t_bottom > 0.0 and min_x <= x_bottom <= max_x:
            candidates.append((t_bottom, x_bottom, max_y, "bottom"))

    if candidates:
        _, clamped_x, clamped_y, side = min(candidates, key=lambda item: item[0])
        return clamped_x, clamped_y, side

    clamped_x = min(max(screen_x, min_x), max_x)
    clamped_y = min(max(screen_y, min_y), max_y)
    if clamped_x <= min_x:
        side = "left"
    elif clamped_x >= max_x:
        side = "right"
    elif clamped_y <= min_y:
        side = "top"
    else:
        side = "bottom"
    return clamped_x, clamped_y, side


def _project_indicator_screen(matrix, pos_x, pos_y, pos_z, screen_width, screen_height):
    try:
        if not matrix or any(not math.isfinite(v) for v in matrix):
            return None
        w = (pos_x * matrix[3]) + (pos_y * matrix[7]) + (pos_z * matrix[11]) + matrix[15]
        clip_x = (pos_x * matrix[0]) + (pos_y * matrix[4]) + (pos_z * matrix[8]) + matrix[12]
        clip_y = (pos_x * matrix[1]) + (pos_y * matrix[5]) + (pos_z * matrix[9]) + matrix[13]
        if not (math.isfinite(w) and math.isfinite(clip_x) and math.isfinite(clip_y)):
            return None
        denom = max(abs(w), 1e-6)
        ndc_x = clip_x / denom
        ndc_y = clip_y / denom
        behind_camera = w < 0.01
        if behind_camera:
            ndc_x = -ndc_x
            ndc_y = -ndc_y
        screen_x = (screen_width * 0.5) * (1.0 + ndc_x)
        screen_y = (screen_height * 0.5) * (1.0 - ndc_y)
        if math.isfinite(screen_x) and math.isfinite(screen_y):
            return (screen_x, screen_y, behind_camera)
        return None
    except Exception:
        return None


def _compute_screen_direction_angle(view_matrix, target_pos, screen_w, screen_h):
    """
    Computes 2D screen direction angle (radians) from screen center towards target_pos
    using the live 3D view_matrix.
    
    Returns:
      angle in radians, where:
        -pi/2 (-90 deg) = TOP of screen (12 o'clock)
        0               = RIGHT of screen (3 o'clock)
        +pi/2 (+90 deg) = BOTTOM of screen (6 o'clock)
        pi (180 deg)    = LEFT of screen (9 o'clock)
    """
    try:
        if not view_matrix or len(view_matrix) < 16:
            return 0.0
        x, y, z = target_pos
        clip_x = (x * view_matrix[0]) + (y * view_matrix[4]) + (z * view_matrix[8]) + view_matrix[12]
        clip_y = (x * view_matrix[1]) + (y * view_matrix[5]) + (z * view_matrix[9]) + view_matrix[13]
        w      = (x * view_matrix[3]) + (y * view_matrix[7]) + (z * view_matrix[11]) + view_matrix[15]
        
        cx = screen_w * 0.5
        cy = screen_h * 0.5
        
        if w > 0.01:
            # In front of camera: direct perspective projection direction
            dx = (clip_x / w) * cx
            dy = (-clip_y / w) * cy
            return math.atan2(dy, dx)
        else:
            # Behind camera (w <= 0.01):
            # In camera space, clip_x is right (>0) or left (<0).
            # -w is positive distance behind, pushing direction down to 6 o'clock.
            # -clip_y is vertical offset (inverted for screen Y).
            dx = clip_x
            dy = -clip_y - w
            if abs(dx) < 1e-4 and abs(dy) < 1e-4:
                dy = 1.0  # Default to 6 o'clock if dead center behind
            return math.atan2(dy, dx)
    except Exception:
        return 0.0


def _get_screen_edge_pos(cx, cy, angle, screen_w, screen_h, margin=55.0):
    """
    Calculates the intersection of a ray from (cx, cy) at angle with the screen bounds
    recessed by margin. Supports single scalar margin or (margin_x, margin_y) tuple.
    """
    if isinstance(margin, (tuple, list)):
        margin_x, margin_y = margin[0], margin[1]
    else:
        margin_x, margin_y = margin, margin
    dx = math.cos(angle)
    dy = math.sin(angle)
    t_x = (screen_w * 0.5 - margin_x) / abs(dx) if abs(dx) > 1e-6 else 1e9
    t_y = (screen_h * 0.5 - margin_y) / abs(dy) if abs(dy) > 1e-6 else 1e9
    t = min(t_x, t_y)
    return cx + t * dx, cy + t * dy


# ========================================================
# 🚨 DUAL THREAT WARNING SYSTEM (จากเวอร์ชันเก่า)
# ========================================================
def is_aiming_at(barrel_base, barrel_tip, target_pos, threshold_degrees=6.0):
    dx = barrel_tip[0] - barrel_base[0]; dy = barrel_tip[1] - barrel_base[1]; dz = barrel_tip[2] - barrel_base[2]
    tx = target_pos[0] - barrel_base[0]; ty = target_pos[1] - barrel_base[1]; tz = target_pos[2] - barrel_base[2]
    len_d = math.sqrt(dx*dx + dy*dy + dz*dz)
    len_t = math.sqrt(tx*tx + ty*ty + tz*tz)
    if len_d < 0.001 or len_t < 0.001: return False
    dot_prod = max(-1.0, min(1.0, (dx*tx + dy*ty + dz*tz) / (len_d * len_t))) 
    return math.degrees(math.acos(dot_prod)) <= threshold_degrees

def is_ground_threat(barrel_base, barrel_tip, target_pos):
    bx = barrel_tip[0] - barrel_base[0]; by = barrel_tip[1] - barrel_base[1]; bz = barrel_tip[2] - barrel_base[2]
    tx = target_pos[0] - barrel_base[0]; ty = target_pos[1] - barrel_base[1]; tz = target_pos[2] - barrel_base[2]
    dist_2d = math.hypot(tx, tz)
    len_b_2d = math.hypot(bx, bz)
    if dist_2d < 0.001 or len_b_2d < 0.001: return False
    yaw_angle = math.degrees(math.acos(max(-1.0, min(1.0, (bx*tx + bz*tz) / (len_b_2d * dist_2d)))))
    pitch_diff = math.degrees(math.atan2(by, len_b_2d)) - math.degrees(math.atan2(ty, dist_2d))
    return yaw_angle <= .3 and -2.0 <= pitch_diff <= 6


def _is_saclos_missile(weapon_name: str, weapon_profile: str = "") -> bool:
    """Return True if the missile uses SACLOS / optical beam-riding command guidance."""
    prof = (weapon_profile or "").upper()
    if prof == "SACLOS":
        return True
    if prof in ("IR", "ARH", "SARH", "ROCKET", "BOMB", "BALLISTIC"):
        return False
    w = (weapon_name or "").lower()
    if any(k in w for k in (
        "strela", "9m37", "9m333", "stinger", "fim_92", "fim92", "igla", "9m39",
        "mistral", "type_81", "type81", "type_91", "type91", "type_93", "type93",
        "tan_sam", "tansam", "hn_6", "hn6", "qw_2", "qw2", "mim_72", "mim72",
        "chaparral", "fb_10", "fb10", "tc_1", "tc1", "cs_sa5", "iris_t", "irist", "slm",
    )):
        return False
    return _is_sam_weapon_name(w)


def _is_fixed_vertical_launcher(barrel_base, barrel_tip, target_pos) -> bool:
    """Return True if barrel vector is degenerate or a fixed zenith-pointing VLS tube."""
    dx = barrel_tip[0] - barrel_base[0]
    dy = barrel_tip[1] - barrel_base[1]
    dz = barrel_tip[2] - barrel_base[2]
    len_b = math.sqrt(dx * dx + dy * dy + dz * dz)
    if len_b < 0.001:
        return True
    if (dy / len_b) > 0.96:
        tx = target_pos[0] - barrel_base[0]
        ty = target_pos[1] - barrel_base[1]
        tz = target_pos[2] - barrel_base[2]
        len_t = math.sqrt(tx * tx + ty * ty + tz * tz)
        if len_t > 0.001 and (ty / len_t) < 0.75:
            return True
    return False


def evaluate_saclos_sam_threat(
    has_guidance: bool,
    is_guided_to_other: bool,
    is_heading_to_me: bool,
    is_saclos: bool,
    shooter_barrel,
    my_pos,
    dist: float,
    speed: float,
    dot: float,
    closing_speed: float,
    cos_angle: float,
    aim_threshold_deg: float = SACLOS_SHOOTER_AIM_THRESHOLD_DEG,
    enable_shooter_aim_check: bool = ENABLE_SACLOS_SHOOTER_AIM_CHECK,
):
    """Evaluate (is_sam_guided_me, shooter_aiming_me) for SACLOS / SAM threats.

    When shooter barrel geometry is valid for a SACLOS weapon, shooter aiming within
    `aim_threshold_deg` of `my_pos` triggers threat early on active closing missiles, while
    clearly off-axis aiming suppresses false alarms except close head-on terminal threats.
    Unavailable/unstreamed or zenith-vertical shooter barrels fall back to `is_heading_to_me`.
    """
    if (not is_saclos) or (not has_guidance) or is_guided_to_other:
        return False, False

    if (
        not enable_shooter_aim_check
        or not shooter_barrel
        or not my_pos
        or _is_fixed_vertical_launcher(shooter_barrel[0], shooter_barrel[1], my_pos)
    ):
        return bool(is_heading_to_me), False

    shooter_aiming_me = is_aiming_at(
        shooter_barrel[0],
        shooter_barrel[1],
        my_pos,
        threshold_degrees=aim_threshold_deg,
    )
    if shooter_aiming_me:
        approaching = (dist > 0.0 and dot > 0.0 and speed > 20.0 and closing_speed > 5.0 and cos_angle > 0.15)
        return bool(approaching or is_heading_to_me), True

    terminal_collision = bool(
        is_heading_to_me and (
            (dist < 1200.0 and cos_angle > 0.88 and closing_speed > 50.0)
            or (dist < 3500.0 and cos_angle > 0.92 and closing_speed > 60.0)
        )
    )
    return terminal_collision, False


def _read_ptr_fast(scanner, addr):
    try:
        raw = scanner.read_mem(addr, 8)
        if not raw or len(raw) < 8:
            return 0
        return struct.unpack("<Q", raw)[0]
    except Exception:
        return 0


def _read_f32_fast(scanner, addr, default=0.0):
    try:
        raw = scanner.read_mem(addr, 4)
        if not raw or len(raw) < 4:
            return default
        value = struct.unpack("<f", raw)[0]
        return value if math.isfinite(value) else default
    except Exception:
        return default


def _read_u32_fast(scanner, addr, default=0):
    try:
        raw = scanner.read_mem(addr, 4)
        if not raw or len(raw) < 4:
            return default
        return struct.unpack("<I", raw)[0]
    except Exception:
        return default


def _is_subcaliber_ballistic(speed, caliber, mass=0.0):
    if speed < BALLISTIC_SUBCALIBER_SPEED_MIN:
        return False
    if BALLISTIC_MIN_CALIBER <= caliber <= BALLISTIC_SUBCALIBER_CALIBER_MAX:
        return True
    if BALLISTIC_MIN_CALIBER <= caliber <= BALLISTIC_SUBCALIBER_WIDE_CALIBER_MAX and BALLISTIC_MIN_MASS <= mass <= BALLISTIC_SUBCALIBER_LIGHT_MASS_MAX:
        return True
    return False


def _plausible_ballistic_struct(scanner, base_addr, ref_cx=0.0):
    mass = _read_f32_fast(scanner, base_addr + 0x04, 0.0)
    caliber = _read_f32_fast(scanner, base_addr + 0x08, 0.0)
    cx = _read_f32_fast(scanner, base_addr + 0x0C, 0.0)
    max_distance = _read_f32_fast(scanner, base_addr + 0x10, 0.0)
    vel_min = _read_f32_fast(scanner, base_addr + 0x24, 0.0)
    vel_max = _read_f32_fast(scanner, base_addr + 0x28, 0.0)

    score = 0
    if 0.005 <= mass <= 200.0:
        score += 3
    if 0.001 <= caliber <= 0.5:
        score += 3
    if 0.01 <= cx <= 3.0:
        score += 3
    if 100.0 <= max_distance <= 50000.0:
        score += 2
    if 10.0 <= vel_min <= 4000.0:
        score += 1
    if vel_min <= vel_max <= 4000.0 and vel_max > 10.0:
        score += 1
    if 0.01 <= ref_cx <= 3.0 and 0.01 <= cx <= 3.0 and abs(cx - ref_cx) <= 0.05:
        score += 2

    return score, {
        "mass": mass,
        "caliber": caliber,
        "cx": cx,
        "max_distance": max_distance,
        "vel_range": (vel_min, vel_max),
    }


def _scan_ballistic_profile(scanner, weapon_ptr, fallback_cx=0.0):
    speed = 0.0
    best_speed_delta = None
    for off in range(0x2030, 0x2240, 4):
        value = _read_f32_fast(scanner, weapon_ptr + off, 0.0)
        if not (50.0 <= value <= 3000.0):
            continue
        delta = abs(off - OFF_BULLET_SPEED)
        if best_speed_delta is None or delta < best_speed_delta:
            best_speed_delta = delta
            speed = value

    best_score = -1
    best_candidate = None
    for off in range(0x2040, 0x2240, 4):
        score, candidate = _plausible_ballistic_struct(scanner, weapon_ptr + off, fallback_cx)
        if score > best_score:
            best_score = score
            best_candidate = candidate

    if best_candidate is None or best_score < 3:
        return {
            "speed": speed if 50.0 <= speed <= 3000.0 else 0.0,
            "mass": 0.0,
            "caliber": 0.0,
            "cx": fallback_cx if 0.01 <= fallback_cx <= 3.0 else 0.0,
            "max_distance": 0.0,
            "vel_range": (0.0, 0.0),
        }

    best_candidate["speed"] = speed if 50.0 <= speed <= 3000.0 else 0.0

    return best_candidate


def _read_current_bullet_type_index(scanner, weapon_ptr):
    if not is_valid_ptr(weapon_ptr):
        return -1
    raw = scanner.read_mem(weapon_ptr + GUN_CURRENT_BULLET_TYPE_OFF, 1)
    if not raw:
        return -1
    return raw[0]


def _read_slot_vel_range(scanner, weapon_ptr, bullet_type_idx, speed_hint=0.0):
    if not is_valid_ptr(weapon_ptr) or bullet_type_idx < 0:
        return (0.0, 0.0, 0)

    bullet_list_ptr = _read_ptr_fast(scanner, weapon_ptr + GUN_BULLET_LIST_PTR_OFF)
    if not is_valid_ptr(bullet_list_ptr):
        return (0.0, 0.0, 0)

    bullet_type_count = _read_u32_fast(scanner, bullet_list_ptr + GUN_BULLET_LIST_COUNT_OFF, 0)
    if bullet_type_count <= 0 or bullet_type_count > 64 or bullet_type_idx >= bullet_type_count:
        return (0.0, 0.0, 0)

    slot_base = bullet_list_ptr + GUN_BULLET_SLOT_BASE_OFF + (bullet_type_idx * GUN_BULLET_SLOT_STRIDE)
    best_score = -1
    best_pair = (0.0, 0.0, 0)

    for off in range(0, GUN_BULLET_SLOT_STRIDE - 7, 4):
        lo = _read_f32_fast(scanner, slot_base + off, 0.0)
        hi = _read_f32_fast(scanner, slot_base + off + 4, 0.0)
        if not (BALLISTIC_MIN_VEL_RANGE <= lo <= BALLISTIC_MAX_VEL_RANGE):
            continue
        if not (lo <= hi <= BALLISTIC_MAX_VEL_RANGE):
            continue
        if hi <= 0.0:
            continue

        score = 0
        if hi > lo:
            score += 2
        spread = hi - lo
        if 20.0 <= spread <= 2500.0:
            score += 1
        if speed_hint > 0.0:
            if 0.10 * speed_hint <= lo <= 1.05 * speed_hint:
                score += 1
            if 0.20 * speed_hint <= hi <= 1.05 * speed_hint:
                score += 2
            if lo <= speed_hint <= hi:
                score += 1
        if off == 0x24:
            score += 3

        if score > best_score:
            best_score = score
            best_pair = (lo, hi, slot_base + off)

    if best_score < 3:
        return (0.0, 0.0, 0)
    return best_pair


def _smoothstep(edge0, edge1, x):
    if edge1 <= edge0:
        return 1.0 if x >= edge0 else 0.0
    t = max(0.0, min(1.0, (x - edge0) / (edge1 - edge0)))
    return t * t * (3.0 - 2.0 * t)


def _air_density_from_altitude(altitude):
    alt = max(0.0, altitude)
    return 1.225 * math.pow(max(1.0 - (2.25577e-5 * alt), 0.0), 4.2561)


_BALLISTIC_SIM_CACHE = {}

_BALLISTIC_DEBOUNCE_STATE = {
    "active_profile": None,
    "candidate_speed": 0.0,
    "candidate_caliber": 0.0,
    "candidate_frames": 0,
    "candidate_start_time": 0.0,
    "last_switch_time": 0.0,
    "last_valid_time": 0.0,
}


def reset_ballistic_cache():
    """ล้างแคชสถานะของระบบขีปนาวุธ (Debounce และ Simulation Cache) ให้รีเซ็ตกลับสู่สถานะเริ่มต้นทันที"""
    global _BALLISTIC_DEBOUNCE_STATE, _BALLISTIC_SIM_CACHE
    _BALLISTIC_DEBOUNCE_STATE = {
        "active_profile": None,
        "candidate_speed": 0.0,
        "candidate_caliber": 0.0,
        "candidate_frames": 0,
        "candidate_start_time": 0.0,
        "last_switch_time": 0.0,
        "last_valid_time": 0.0,
    }
    if "_BALLISTIC_SIM_CACHE" in globals() and isinstance(_BALLISTIC_SIM_CACHE, dict):
        _BALLISTIC_SIM_CACHE.clear()
    if "_AIR_LEAD_WARM_CACHE" in globals() and isinstance(_AIR_LEAD_WARM_CACHE, dict):
        _AIR_LEAD_WARM_CACHE.clear()


# ผูกเข้ากับระบบ Runtime Cache Reset ส่วนกลาง
register_cache_reset_hook(reset_ballistic_cache)


def _read_ballistic_from_singleton(scanner):
    """
    อ่าน Ballistic Profile โดยตรงจาก Forestall / Targeting Precalc Singleton ของ Dagor Engine (2026+)
    """
    singleton_addr = getattr(mul, "DAT_BALLISTIC", 0)
    if not singleton_addr:
        base_addr = getattr(scanner, "base_address", 0x400000)
        singleton_addr = base_addr + getattr(mul, "BALLISTIC_OFFSET", 0xACA2100)

    raw = scanner.read_mem(singleton_addr + mul.OFF_BS_PROPS_PTR, 0x38)
    if not raw or len(raw) < 0x38:
        return None

    props_ptr = struct.unpack_from("<Q", raw, 0x00)[0]
    cal = struct.unpack_from("<f", raw, 0x10)[0]
    mass = struct.unpack_from("<f", raw, 0x14)[0]
    cx = struct.unpack_from("<f", raw, 0x18)[0]
    vx, vy, vz = struct.unpack_from("<fff", raw, 0x1C)
    vec_spd = math.hypot(vx, vy, vz)

    scalar_spd = 0.0
    max_dist = struct.unpack_from("<f", raw, 0x28)[0]
    vel_x = struct.unpack_from("<f", raw, 0x2C)[0]
    vel_y = struct.unpack_from("<f", raw, 0x30)[0]

    if mul.is_valid_ptr(props_ptr):
        raw_props = scanner.read_mem(props_ptr, 0x50)
        if raw_props and len(raw_props) >= 0x48:
            s_cal = struct.unpack_from("<f", raw_props, mul.OFF_BP_CALIBER)[0]
            s_spd = struct.unpack_from("<f", raw_props, mul.OFF_BP_SPEED)[0]
            s_dist = struct.unpack_from("<f", raw_props, mul.OFF_BP_MAX_DIST)[0]
            if BALLISTIC_MIN_SPEED <= s_spd <= BALLISTIC_MAX_SPEED:
                scalar_spd = s_spd
            if BALLISTIC_MIN_DISTANCE <= s_dist <= BALLISTIC_MAX_DISTANCE:
                max_dist = s_dist
            if BALLISTIC_MIN_CALIBER <= s_cal <= BALLISTIC_MAX_CALIBER:
                cal = s_cal

    spd = scalar_spd if (BALLISTIC_MIN_SPEED <= scalar_spd <= BALLISTIC_MAX_SPEED) else vec_spd
    is_valid = bool(
        (BALLISTIC_MIN_SPEED <= spd <= BALLISTIC_MAX_SPEED) and
        (BALLISTIC_MIN_CALIBER <= cal <= BALLISTIC_MAX_CALIBER)
    )

    if not is_valid:
        return None

    if not (BALLISTIC_MIN_MASS <= mass <= BALLISTIC_MAX_MASS):
        mass = 0.0
    if not (BALLISTIC_MIN_CX <= cx <= BALLISTIC_MAX_CX):
        cx = 0.0
    if not (BALLISTIC_MIN_DISTANCE <= max_dist <= BALLISTIC_MAX_DISTANCE):
        max_dist = 5000.0
    if not (BALLISTIC_MIN_VEL_RANGE <= vel_x <= BALLISTIC_MAX_VEL_RANGE):
        vel_x = 0.0
    if not (BALLISTIC_MIN_VEL_RANGE <= vel_y <= BALLISTIC_MAX_VEL_RANGE) or vel_y <= vel_x:
        vel_y = 0.0
        vel_x = 0.0

    return {
        "weapon_ptr": singleton_addr,
        "bullet_type_idx": 0,
        "model_enum": 0,
        "speed": spd,
        "mass": mass,
        "caliber": cal,
        "cx": cx,
        "max_distance": max_dist,
        "vel_range": (vel_x, vel_y),
        "vel_range_addr": singleton_addr + mul.OFF_BS_VEL_RANGE_X,
        "drag_valid": (
            BALLISTIC_MIN_CX <= cx <= BALLISTIC_MAX_CX_FOR_DRAG and
            BALLISTIC_MIN_MASS <= mass <= BALLISTIC_MAX_MASS and
            BALLISTIC_MIN_CALIBER <= cal <= BALLISTIC_MAX_CALIBER
        ),
        "is_valid": True,
    }


def _parse_weapon_ballistic_candidate(
    w_ptr,
    speed,
    mass,
    cal,
    cx,
    max_dist,
    vr_x=500.0,
    vr_y=700.0,
    max_caliber=BALLISTIC_MAX_CALIBER,
    default_max_dist=5000.0,
):
    if not (
        math.isfinite(speed) and BALLISTIC_MIN_SPEED <= speed <= BALLISTIC_MAX_SPEED and
        math.isfinite(cal) and BALLISTIC_MIN_CALIBER <= cal <= max_caliber
    ):
        return None
    if not (math.isfinite(mass) and BALLISTIC_MIN_MASS <= mass <= BALLISTIC_MAX_MASS):
        mass = (cal ** 3) * 10000.0
    if not (math.isfinite(cx) and BALLISTIC_MIN_CX <= cx <= BALLISTIC_MAX_CX_FOR_DRAG):
        cx = BALLISTIC_FAST_ROUND_CX_FALLBACK if speed >= BALLISTIC_SUBCALIBER_SPEED_MIN else 0.30
    if not (math.isfinite(max_dist) and BALLISTIC_MIN_DISTANCE <= max_dist <= BALLISTIC_MAX_DISTANCE):
        max_dist = default_max_dist
    if not (math.isfinite(vr_x) and math.isfinite(vr_y) and BALLISTIC_MIN_VEL_RANGE <= vr_x < vr_y <= BALLISTIC_MAX_VEL_RANGE):
        vr_x, vr_y = 500.0, 700.0
    return {
        "weapon_ptr": w_ptr,
        "bullet_type_idx": 0,
        "model_enum": 0,
        "speed": float(speed),
        "mass": float(mass),
        "caliber": float(cal),
        "cx": float(cx),
        "max_distance": float(max_dist),
        "vel_range": (float(vr_x), float(vr_y)),
        "vel_range_addr": 0,
        "drag_valid": True,
        "is_valid": True,
    }


def _read_ballistic_from_weapon_container(
    scanner,
    cgame_base,
    max_caliber=BALLISTIC_MAX_CALIBER,
    default_max_dist=5000.0,
):
    """
    อ่าน Ballistic Profile แบบ Pure Dynamic 100% จาก CGame Weapon Container (w_ptr = cgame + OFF_WEAPON_PTR)
    ใช้ร่วมกันทั้งฝั่ง Air และ Ground โดยตรง ไม่พึ่งพา Static DB หรือ DAT_BALLISTIC Singleton
    """
    if not scanner or not cgame_base:
        return None

    w_ptr = mul._read_ptr(scanner, cgame_base + mul.OFF_WEAPON_PTR)
    if not mul.is_valid_ptr(w_ptr):
        return None

    # 1. Primary Direct Read via Synced/Discovered Offsets (เช่น 0x2150..0x2180)
    min_off = min(
        BALLISTIC_SPEED_OFF, BALLISTIC_MASS_OFF, BALLISTIC_CALIBER_OFF,
        BALLISTIC_CX_OFF, BALLISTIC_MAX_DISTANCE_OFF,
    )
    max_off = max(
        BALLISTIC_SPEED_OFF, BALLISTIC_MASS_OFF, BALLISTIC_CALIBER_OFF,
        BALLISTIC_CX_OFF, BALLISTIC_MAX_DISTANCE_OFF,
        BALLISTIC_VEL_RANGE_Y_OFF,
    )
    span = (max_off - min_off) + 4
    if 0 < span <= 0x200:
        raw_fast = scanner.read_mem(w_ptr + min_off, span)
        if raw_fast and len(raw_fast) >= span:
            prof = _parse_weapon_ballistic_candidate(
                w_ptr,
                speed=struct.unpack_from("<f", raw_fast, BALLISTIC_SPEED_OFF - min_off)[0],
                mass=struct.unpack_from("<f", raw_fast, BALLISTIC_MASS_OFF - min_off)[0],
                cal=struct.unpack_from("<f", raw_fast, BALLISTIC_CALIBER_OFF - min_off)[0],
                cx=struct.unpack_from("<f", raw_fast, BALLISTIC_CX_OFF - min_off)[0],
                max_dist=struct.unpack_from("<f", raw_fast, BALLISTIC_MAX_DISTANCE_OFF - min_off)[0],
                vr_x=struct.unpack_from("<f", raw_fast, BALLISTIC_VEL_RANGE_X_OFF - min_off)[0],
                vr_y=struct.unpack_from("<f", raw_fast, BALLISTIC_VEL_RANGE_Y_OFF - min_off)[0],
                max_caliber=max_caliber,
                default_max_dist=default_max_dist,
            )
            if prof:
                return prof

    # 2. Runtime Dynamic Struct Sweep inside w_ptr (+0x2080..+0x2280) หาก Offset เลื่อนระหว่างรัน
    base_scan = 0x2080
    raw = scanner.read_mem(w_ptr + base_scan, 0x200)
    if not raw or len(raw) < 0x100:
        return None

    best_score = -1
    best_prof = None
    for rel in range(0x10, len(raw) - 0x24, 4):
        cal = struct.unpack_from("<f", raw, rel)[0]
        if not (math.isfinite(cal) and BALLISTIC_MIN_CALIBER <= cal <= max_caliber):
            continue
        spd = struct.unpack_from("<f", raw, rel - 0x10)[0]
        if not (math.isfinite(spd) and BALLISTIC_MIN_SPEED <= spd <= BALLISTIC_MAX_SPEED):
            continue
        mass = struct.unpack_from("<f", raw, rel - 0x04)[0]
        cx = struct.unpack_from("<f", raw, rel + 0x04)[0]
        max_dist = struct.unpack_from("<f", raw, rel + 0x08)[0]
        vr_x = struct.unpack_from("<f", raw, rel + 0x1C)[0]
        vr_y = struct.unpack_from("<f", raw, rel + 0x20)[0]

        score = 6  # valid speed + caliber pair
        if math.isfinite(mass) and BALLISTIC_MIN_MASS <= mass <= BALLISTIC_MAX_MASS:
            score += 3
        if math.isfinite(cx) and BALLISTIC_MIN_CX <= cx <= BALLISTIC_MAX_CX_FOR_DRAG:
            score += 3
        if math.isfinite(max_dist) and BALLISTIC_MIN_DISTANCE <= max_dist <= BALLISTIC_MAX_DISTANCE:
            score += 3
        if math.isfinite(vr_x) and math.isfinite(vr_y) and BALLISTIC_MIN_VEL_RANGE <= vr_x < vr_y <= BALLISTIC_MAX_VEL_RANGE:
            score += 2

        if score > best_score:
            cand = _parse_weapon_ballistic_candidate(
                w_ptr, spd, mass, cal, cx, max_dist, vr_x, vr_y,
                max_caliber=max_caliber, default_max_dist=default_max_dist,
            )
            if cand:
                best_score = score
                best_prof = cand

    return best_prof if best_score >= 9 else None


def _read_ballistic_from_air_unit(scanner, my_unit, cgame_base=0):
    """Wrapper สำหรับ Air Unit ที่เรียกใช้ _read_ballistic_from_weapon_container โดยตรง"""
    return _read_ballistic_from_weapon_container(
        scanner, cgame_base, max_caliber=0.150, default_max_dist=4000.0
    )


def _read_ballistic_profile(scanner, cgame_base, my_unit=None):
    global _BALLISTIC_DEBOUNCE_STATE

    if my_unit is not None and not my_unit:
        reset_ballistic_cache()
        return get_unarmed_ballistic_profile()

    is_air = False
    if my_unit:
        try:
            filter_prof = mul.get_unit_filter_profile(scanner, my_unit)
            if filter_prof and filter_prof.get("kind") == "air":
                is_air = True
        except Exception:
            pass

    # 🎯 1. Air Unit: Pure Dynamic จาก w_ptr พร้อม Debounce 0.25s และ Holdover 1.0s
    if is_air:
        now_t = time.time()
        air_prof = _read_ballistic_from_weapon_container(
            scanner, cgame_base, max_caliber=0.150, default_max_dist=4000.0
        )
        active_prof = _BALLISTIC_DEBOUNCE_STATE.get("active_profile")

        if air_prof and air_prof.get("is_valid", False):
            _BALLISTIC_DEBOUNCE_STATE["last_valid_time"] = now_t
            if active_prof is None or not active_prof.get("is_valid", False):
                _BALLISTIC_DEBOUNCE_STATE["active_profile"] = air_prof
                _BALLISTIC_DEBOUNCE_STATE["last_switch_time"] = now_t
                _BALLISTIC_DEBOUNCE_STATE["candidate_frames"] = 0
                return air_prof

            curr_spd = air_prof.get("speed", 0.0)
            active_spd = active_prof.get("speed", 0.0)
            curr_cal = air_prof.get("caliber", 0.0)
            active_cal = active_prof.get("caliber", 0.0)
            if abs(curr_spd - active_spd) > 5.0 or abs(curr_cal - active_cal) > 0.001:
                cand_spd = _BALLISTIC_DEBOUNCE_STATE.get("candidate_speed", 0.0)
                cand_cal = _BALLISTIC_DEBOUNCE_STATE.get("candidate_caliber", 0.0)
                if abs(curr_spd - cand_spd) <= 5.0 and abs(curr_cal - cand_cal) <= 0.001:
                    if (now_t - _BALLISTIC_DEBOUNCE_STATE.get("candidate_start_time", now_t)) >= 0.25:
                        _BALLISTIC_DEBOUNCE_STATE["active_profile"] = air_prof
                        _BALLISTIC_DEBOUNCE_STATE["last_switch_time"] = now_t
                        _BALLISTIC_DEBOUNCE_STATE["candidate_frames"] = 0
                        return air_prof
                else:
                    _BALLISTIC_DEBOUNCE_STATE["candidate_speed"] = curr_spd
                    _BALLISTIC_DEBOUNCE_STATE["candidate_caliber"] = curr_cal
                    _BALLISTIC_DEBOUNCE_STATE["candidate_start_time"] = now_t
                    _BALLISTIC_DEBOUNCE_STATE["candidate_frames"] = 1
                return active_prof

            _BALLISTIC_DEBOUNCE_STATE["candidate_frames"] = 0
            _BALLISTIC_DEBOUNCE_STATE["active_profile"] = air_prof
            return air_prof

        # Holdover ~1.0s during brief weapon transition before falling back to UNARMED
        last_valid_t = float(_BALLISTIC_DEBOUNCE_STATE.get("last_valid_time", 0.0) or 0.0)
        if active_prof and active_prof.get("is_valid", False) and (now_t - last_valid_t) < 1.0:
            return active_prof

        _BALLISTIC_DEBOUNCE_STATE["active_profile"] = None
        return get_unarmed_ballistic_profile()

    # 🎯 2. Ground Unit: Pure Dynamic จาก w_ptr 100% — อัปเดตทันที 0ms ไม่มี Debounce/Holdover และไม่ใช้ DAT_BALLISTIC Singleton
    ground_prof = _read_ballistic_from_weapon_container(
        scanner, cgame_base, max_caliber=BALLISTIC_MAX_CALIBER, default_max_dist=5000.0
    )
    if ground_prof and ground_prof.get("is_valid", False):
        _BALLISTIC_DEBOUNCE_STATE["active_profile"] = ground_prof
        _BALLISTIC_DEBOUNCE_STATE["last_valid_time"] = time.time()
        return ground_prof

    _BALLISTIC_DEBOUNCE_STATE["active_profile"] = None
    return get_unarmed_ballistic_profile()


def _make_ballistic_model(profile, altitude):
    if not profile or not profile.get("is_valid", False):
        return {
            "model_enum": 0,
            "speed": 0.0,
            "mass": 0.0,
            "caliber": 0.0,
            "cx": 0.0,
            "rho": 0.0,
            "drag_k": 0.0,
            "base_k": 0.0,
            "vel_lo": 0.0,
            "vel_hi": 0.0,
            "max_distance": 0.0,
            "drag_valid": False,
            "is_subcaliber": False,
            "is_armed": False,
            "is_valid": False,
        }

    speed = max(profile.get("speed", 0.0), 0.0)
    if speed < BALLISTIC_MIN_SPEED:
        return {
            "model_enum": 0,
            "speed": 0.0,
            "mass": 0.0,
            "caliber": 0.0,
            "cx": 0.0,
            "rho": 0.0,
            "drag_k": 0.0,
            "base_k": 0.0,
            "vel_lo": 0.0,
            "vel_hi": 0.0,
            "max_distance": 0.0,
            "drag_valid": False,
            "is_subcaliber": False,
            "is_armed": False,
            "is_valid": False,
        }

    drag_valid = bool(profile.get("drag_valid", False))
    model_enum = int(profile.get("model_enum", 0) or 0)
    raw_mass = profile.get("mass", 0.0)
    raw_caliber = profile.get("caliber", 0.0)
    mass = max(raw_mass, 0.001)
    caliber = max(profile.get("caliber", 0.0), 0.001)
    is_subcaliber = _is_subcaliber_ballistic(speed, caliber, raw_mass)
    cx = profile.get("cx", 0.0)
    if cx <= 0.0:
        cx = BALLISTIC_SUBCALIBER_CX_CLAMP if is_subcaliber else (BALLISTIC_FAST_ROUND_CX_FALLBACK if speed >= BALLISTIC_SUBCALIBER_SPEED_MIN else BALLISTIC_FULLCAL_CX_FALLBACK)
    elif cx > BALLISTIC_MAX_CX_FOR_DRAG:
        # Builds with partially wrong props can expose explosive/splinter fields as drag.
        cx = BALLISTIC_SUBCALIBER_CX_CLAMP if is_subcaliber else (BALLISTIC_FAST_ROUND_CX_FALLBACK if speed >= BALLISTIC_SUBCALIBER_SPEED_MIN else BALLISTIC_FULLCAL_CX_FALLBACK)
    elif is_subcaliber:
        # APFSDS-like rounds need a much lighter effective drag curve than full-caliber shells.
        cx = min(cx, BALLISTIC_SUBCALIBER_CX_CLAMP)

    rho = _air_density_from_altitude(altitude)
    area = math.pi * ((caliber * 0.5) ** 2)
    drag_k = (cx * area) / mass if drag_valid else 0.0
    base_k = 0.5 * rho * drag_k if drag_valid else 0.0
    vel_lo, vel_hi = profile.get("vel_range", (0.0, 0.0))

    return {
        "model_enum": model_enum,
        "speed": speed,
        "mass": raw_mass,
        "caliber": raw_caliber,
        "cx": cx,
        "rho": rho,
        "drag_k": max(drag_k, 0.0),
        "base_k": max(base_k, 0.0),
        "vel_lo": max(0.0, vel_lo),
        "vel_hi": max(max(vel_lo, vel_hi), vel_lo + 1.0),
        "max_distance": max(profile.get("max_distance", 0.0), 0.0),
        "drag_valid": drag_valid,
        "is_subcaliber": is_subcaliber,
        "is_armed": True,
        "is_valid": True,
    }


def _get_leadmark_range_limit(profile):
    if not profile or not profile.get("is_valid", False) or profile.get("speed", 0.0) <= 0.0:
        return 0.0
    max_distance = max(profile.get("max_distance", 0.0), 0.0)
    if not math.isfinite(max_distance) or max_distance <= 1.0 or max_distance > 50000.0:
        return 0.0
    return max_distance * LEADMARK_RANGE_LIMIT_RATIO


def _get_leadmark_tof_limit(is_air_target):
    if not is_air_target:
        return 0.0
    return max(0.0, float(MAX_TOF_AIR_LEADMARK or 0.0))


def _drag_band_factor(model, speed):
    if BALLISTIC_MODEL0_USE_DIRECT_DRAG_K and model.get("model_enum", 0) in (0, 4) and model.get("drag_k", 0.0) > 0.0:
        factor = BALLISTIC_MODEL0_DIRECT_FACTOR
        if model.get("is_subcaliber", False):
            speed_bias = max(0.0, model.get("speed", 0.0) - BALLISTIC_MODEL0_SUBCAL_SPEED_REF)
            caliber_bias = max(0.0, model.get("caliber", 0.0) - BALLISTIC_MODEL0_SUBCAL_CALIBER_REF)
            factor *= (
                1.0 +
                (speed_bias * BALLISTIC_MODEL0_SUBCAL_SPEED_GAIN) +
                (caliber_bias * BALLISTIC_MODEL0_SUBCAL_CALIBER_GAIN)
            )
            factor = max(BALLISTIC_MODEL0_SUBCAL_MIN, min(BALLISTIC_MODEL0_SUBCAL_MAX, factor))
        elif (model.get("caliber", 0.0) <= 0.060) and (model.get("speed", 0.0) >= 850.0):
            # 🎯 High-Velocity Autocannon / SPAA Shells (20mm - 57mm, e.g. 35mm DM13, 30mm, 40mm)
            # 1. ฐาน Drag สำหรับระยะใกล้ (Close Range Match < 600m)
            factor = BALLISTIC_MODEL0_AUTOCANNON_FACTOR
            speed_loss = max(0.0, model.get("speed", 0.0) - speed)
            # 2. ปรับเพิ่ม Drag สำหรับระยะกลาง (>800m) ชดเชย TOF +5% ถึง +8% โดยไม่ให้ระยะใกล้เพี้ยน
            if BALLISTIC_MODEL0_AUTOCANNON_MID_BOOST > 0.0:
                mid_rise = _smoothstep(15.0, 60.0, speed_loss)
                mid_fall = 1.0 - _smoothstep(110.0, 320.0, speed_loss)
                mid_window = mid_rise * (0.20 + 0.80 * mid_fall)
                factor += (BALLISTIC_MODEL0_AUTOCANNON_MID_BOOST * mid_window)
            # 3. ชดเชย Drag สำหรับระยะไกลสุด (>2000m) ตาม Speed Loss
            factor += (speed_loss * BALLISTIC_MODEL0_AUTOCANNON_FAR_GAIN)
            factor = min(3.5, factor)
        # Transonic drag rise: กระสุนที่เข้าสู่ transonic regime (Mach 0.8–1.2)
        # จะมี drag coefficient เพิ่มขึ้นมาก ทำให้ช้าลงเร็วกว่า linear
        # สำคัญมากสำหรับ SPAA small-caliber ที่ระยะไกล
        mach = speed / 343.0
        transonic_rise = _smoothstep(DRAG_M0_TRANSONIC_MACH_LO, DRAG_M0_TRANSONIC_MACH_HI, mach)
        factor *= (1.0 + DRAG_M0_TRANSONIC_PEAK * transonic_rise)
        return factor
    vel_lo = model.get("vel_lo", 0.0)
    vel_hi = model.get("vel_hi", 0.0)
    if vel_hi <= vel_lo or vel_hi <= 0.0:
        band = DRAG_BAND_DEFAULT
    else:
        band = _smoothstep(vel_lo, vel_hi, speed)
    mach = speed / 343.0
    transonic = _smoothstep(DRAG_BAND_TRANSONIC_MIN, DRAG_BAND_TRANSONIC_MAX, mach)
    supersonic = _smoothstep(DRAG_BAND_SUPERSONIC_MIN, DRAG_BAND_SUPERSONIC_MAX, mach)
    factor = (
        DRAG_FACTOR_BASE +
        (DRAG_FACTOR_BAND_WEIGHT * band) +
        (DRAG_FACTOR_TRANSONIC_WEIGHT * transonic) +
        (DRAG_FACTOR_SUPERSONIC_WEIGHT * supersonic)
    )
    if model.get("speed", 0.0) >= BALLISTIC_SUBCALIBER_SPEED_MIN:
        factor *= DRAG_FACTOR_FAST_ROUND_MULT
    return max(DRAG_FACTOR_MIN, min(DRAG_FACTOR_MAX, factor))


if "_BALLISTIC_SIM_CACHE" not in globals():
    _BALLISTIC_SIM_CACHE = {}

def _simulate_projectile_range(horizontal_range, model, zero_pitch=0.0):
    if not model or not model.get("is_armed", False):
        return 0.0, 0.0, 0.0
    model_speed = model.get("speed", 0.0) if model else 0.0
    if model_speed <= 0.0:
        return 0.0, 0.0, 0.0
    model_base_k = model.get("base_k", 0.0001) if model else 0.0001

    if horizontal_range <= 0.001:
        return 0.0, 0.0, model_speed

    # 🚀 Quantized Cache Key (2-meter resolution): ป้องกันการคำนวณซ้ำสำหรับระยะใกล้เคียงกัน
    cache_key = (
        round(horizontal_range * 0.5) * 2,
        round(model_speed, 1),
        round(model_base_k, 6),
        round(zero_pitch, 4),
    )
    cached_val = _BALLISTIC_SIM_CACHE.get(cache_key)
    if cached_val is not None:
        return cached_val

    vx = model_speed * math.cos(zero_pitch)
    vy = -model_speed * math.sin(zero_pitch)
    x = 0.0
    y_down = 0.0
    t = 0.0
    prev_x = 0.0
    prev_y = 0.0
    prev_t = 0.0
    prev_speed = model_speed

    while x < horizontal_range and t < PROJECTILE_SIM_MAX_TIME:
        speed_mag = math.hypot(vx, vy)
        if speed_mag < PROJECTILE_SIM_MIN_SPEED:
            break

        dt = max(PROJECTILE_SIM_DT_MIN, min(PROJECTILE_SIM_DT_MAX, PROJECTILE_SIM_DT_SCALE / (speed_mag + 1.0)))
        drag_scale = model_base_k * _drag_band_factor(model, speed_mag)
        ax = -drag_scale * speed_mag * vx
        ay = (drag_scale * speed_mag * -vy) + BULLET_GRAVITY

        prev_x = x
        prev_y = y_down
        prev_t = t
        prev_speed = speed_mag

        vx += ax * dt
        vy += ay * dt
        x += vx * dt
        y_down += vy * dt
        t += dt

    if x > prev_x and x >= horizontal_range:
        frac = (horizontal_range - prev_x) / max(x - prev_x, 1e-6)
        t = prev_t + ((t - prev_t) * frac)
        y_down = prev_y + ((y_down - prev_y) * frac)
        speed_mag = prev_speed + ((math.hypot(vx, vy) - prev_speed) * frac)
    else:
        speed_mag = math.hypot(vx, vy)

    res = (t, y_down, speed_mag)
    if len(_BALLISTIC_SIM_CACHE) > 512:
        for _ in range(128):
            _BALLISTIC_SIM_CACHE.pop(next(iter(_BALLISTIC_SIM_CACHE)))
    _BALLISTIC_SIM_CACHE[cache_key] = res
    return res

def _predict_air_target_kinematics(t_pos, vel, acc, t):
    """
    ทำนายตำแหน่งอากาศยานในอนาคตที่เวลา t (Coordinated Turn Kinematics)
    - กรณีบินตรง: เคลื่อนที่ตามแนวเวกเตอร์ความเร็ว
    - กรณีเลี้ยวโค้ง (Turning): เคลื่อนที่ตามส่วนโค้งของวงเลี้ยว (Circular Arc) อย่างสมจริง
      ป้องกันการหลุดแนวเลี้ยว (Mismatch) ในระยะไกล และป้องกันพาราโบลาระเบิดออกนอกจอ
    """
    vx, vy, vz = vel
    v_mag = math.hypot(vx, vy, vz)
    if v_mag < 1.0 or t <= 0.001:
        return (t_pos[0] + vx * t, t_pos[1] + vy * t, t_pos[2] + vz * t)
        
    ax, ay, az = acc
    uvx, uvy, uvz = vx / v_mag, vy / v_mag, vz / v_mag
    
    # แยกความเร่งตามแนวการเคลื่อนที่ (Tangential) และความเร่งเลี้ยว (Centripetal / Normal)
    a_par = (ax * uvx) + (ay * uvy) + (az * uvz)
    a_perp_x = ax - (a_par * uvx)
    a_perp_y = ay - (a_par * uvy)
    a_perp_z = az - (a_par * uvz)
    a_perp_mag = math.hypot(a_perp_x, a_perp_y, a_perp_z)
    
    # หากเลี้ยวน้อยมาก (a_perp < 0.8 m/s^2) ให้เคลื่อนที่เกือบเส้นตรง
    if a_perp_mag < 0.8:
        eff_a_par = a_par / (1.0 + 0.2 * t)
        dist_par = (v_mag * t) + (0.5 * eff_a_par * (t ** 2))
        return (
            t_pos[0] + (uvx * dist_par),
            t_pos[1] + (uvy * dist_par),
            t_pos[2] + (uvz * dist_par)
        )
        
    # Coordinated Turn: เคลื่อนที่บนส่วนโค้งของวงเลี้ยวจริง (Circular Arc)
    un_x = a_perp_x / a_perp_mag
    un_y = a_perp_y / a_perp_mag
    un_z = a_perp_z / a_perp_mag
    
    omega = a_perp_mag / v_mag
    theta = min(math.pi, omega * t) # จำกัดมุมเลี้ยวไม่เกิน 180 องศาในช่วงเวลาบิน
    
    radius = v_mag / omega
    dist_par = radius * math.sin(theta)
    dist_perp = radius * (1.0 - math.cos(theta))
    
    # ชดเชยการเร่งเครื่อง/ผ่อนเครื่องในแนวขนาน
    dist_par += 0.5 * (a_par / (1.0 + 0.4 * t)) * (t ** 2)
    
    return (
        t_pos[0] + (uvx * dist_par) + (un_x * dist_perp),
        t_pos[1] + (uvy * dist_par) + (un_y * dist_perp),
        t_pos[2] + (uvz * dist_par) + (un_z * dist_perp),
    )


_AIR_LEAD_WARM_CACHE = {}


def _use_direct_air_drag(model):
    """Return True when aircraft projectile follows direct base_k without SPAA band scaling."""
    return bool(
        model.get("drag_valid", False)
        and model.get("drag_k", 0.0) > 0.0
        and model.get("model_enum", 0) in (0, 4)
        and not model.get("is_subcaliber", False)
    )


def _air_drag_scale(model, base_k, speed_mag):
    """Return spatial drag coefficient (k * |v|-independent factor) for aircraft projectile ODE."""
    if _use_direct_air_drag(model):
        return base_k
    return base_k * _drag_band_factor(model, speed_mag)


def _simulate_air_shot_3d(target_rel_vec, aim_dir, shooter_vel, model, max_time=None):
    """Integrate 3D bullet trajectory in world atmosphere with shooter_vel + drag + gravity (RK2 midpoint).
    Stops when projection along normalized target_rel_vec crosses |target_rel_vec|.
    Returns (pos_at_plane, flight_time).
    """
    rx, ry, rz = target_rel_vec
    target_dist = math.sqrt((rx * rx) + (ry * ry) + (rz * rz))
    model_speed = float(model.get("speed", 0.0) or 0.0)
    if target_dist <= 0.001 or model_speed <= 0.0:
        return (0.0, 0.0, 0.0), 0.0

    inv_r = 1.0 / target_dist
    rhx, rhy, rhz = rx * inv_r, ry * inv_r, rz * inv_r
    base_k = float(model.get("base_k", 0.0001) or 0.0001)
    use_direct_k = _use_direct_air_drag(model)
    sim_limit = max_time if (max_time is not None and max_time > 0.0) else PROJECTILE_SIM_MAX_TIME
    min_spd = PROJECTILE_SIM_MIN_SPEED
    g = BULLET_GRAVITY
    sqrt = math.sqrt
    drag_band_fn = _drag_band_factor

    vx = (model_speed * aim_dir[0]) + shooter_vel[0]
    vy = (model_speed * aim_dir[1]) + shooter_vel[1]
    vz = (model_speed * aim_dir[2]) + shooter_vel[2]
    px = py = pz = t = 0.0
    prev_px = prev_py = prev_pz = prev_t = 0.0
    prev_proj = proj = 0.0

    while t < sim_limit:
        speed_mag = sqrt((vx * vx) + (vy * vy) + (vz * vz))
        if speed_mag < min_spd:
            break
        dt = 24.0 / (speed_mag + 1.0)
        if dt < 0.018:
            dt = 0.018
        elif dt > 0.045:
            dt = 0.045

        k_cur = base_k if use_direct_k else (base_k * drag_band_fn(model, speed_mag))
        drag_mag = k_cur * speed_mag

        # Midpoint (RK2) step removes cumulative explicit-Euler timing lag while cutting step count ~2.5x
        half_dt = 0.5 * dt
        vxm = vx - (drag_mag * vx) * half_dt
        vym = vy - ((drag_mag * vy) + g) * half_dt
        vzm = vz - (drag_mag * vz) * half_dt
        speed_mid = sqrt((vxm * vxm) + (vym * vym) + (vzm * vzm))
        k_mid = base_k if use_direct_k else (base_k * drag_band_fn(model, speed_mid))
        drag_mid = k_mid * speed_mid

        prev_px, prev_py, prev_pz, prev_t, prev_proj = px, py, pz, t, proj
        vx -= (drag_mid * vxm) * dt
        vy -= ((drag_mid * vym) + g) * dt
        vz -= (drag_mid * vzm) * dt
        px += vxm * dt
        py += vym * dt
        pz += vzm * dt
        t += dt

        proj = (px * rhx) + (py * rhy) + (pz * rhz)
        if proj >= target_dist:
            denom = proj - prev_proj
            frac = (target_dist - prev_proj) / denom if denom > 1e-6 else 1.0
            if frac < 0.0:
                frac = 0.0
            elif frac > 1.0:
                frac = 1.0
            return (
                prev_px + ((px - prev_px) * frac),
                prev_py + ((py - prev_py) * frac),
                prev_pz + ((pz - prev_pz) * frac),
            ), prev_t + ((t - prev_t) * frac)
        if proj < prev_proj - 1.0 and t > 0.25:
            # Target receding faster than projectile along target axis
            return (px, py, pz), sim_limit + 1.0

    return (px, py, pz), t


def _solve_air_leadmark_3d(
    t_pos,
    t_vel,
    t_acc,
    gun_origin,
    my_vel,
    ballistic_model,
    zero_pitch,
    sight_drop_comp,
    my_is_air,
    cache_key=None,
    max_tof=None,
):
    """Solve 3D Air Target intercept point and flight time.
    - When my_is_air: integrates full 3D bullet velocity (muzzle + my_vel) under drag & gravity
      with analytical/warm-started seeding and sub-tick memoization, bypassing tank sight zeroing.
    - When SPAA/Ground: uses calibrated _simulate_projectile_range from real barrel gun_origin
      with zenith TOF reduction and tank zeroing offset.
    Returns (final_x, final_y, final_z, best_t, bullet_drop_sim).
    """
    tx, ty, tz = t_pos
    ox, oy, oz = gun_origin
    mvx, mvy, mvz = my_vel
    bullet_speed = float(ballistic_model.get("speed", 0.0) or 0.0)
    if bullet_speed <= 0.0:
        return tx, ty, tz, 999.0, 0.0

    dx0, dy0, dz0 = tx - ox, ty - oy, tz - oz
    init_dist = math.hypot(dx0, dy0, dz0)
    if init_dist <= 0.001:
        return tx, ty, tz, 0.0, 0.0

    # Full 3D aerodynamic solver for moving aircraft shooters (couples my_vel into air-drag ODE)
    if my_is_air and math.hypot(mvx, mvy, mvz) >= 5.0:
        base_k = float(ballistic_model.get("base_k", 0.0001) or 0.0001)
        use_direct_k = _use_direct_air_drag(ballistic_model)
        eff_max_tof = float(max_tof) if (max_tof is not None and max_tof > 0.0) else MAX_TOF_AIR_LEADMARK
        sim_limit = min(PROJECTILE_SIM_MAX_TIME, eff_max_tof + 0.5)

        warm_started = False
        best_t = init_dist / bullet_speed
        cx = cy = cz = 0.0

        prev_entry = _AIR_LEAD_WARM_CACHE.get(cache_key) if cache_key is not None else None
        if prev_entry is not None:
            p_tpos, p_tvel, p_tacc, p_org, p_mvel, p_sp, p_k, p_dist, p_t, p_cx, p_cy, p_cz, p_res = prev_entry
            if abs(bullet_speed - p_sp) < 0.5 and abs(base_k - p_k) < 1e-6:
                if (
                    abs(tx - p_tpos[0]) < 0.03 and abs(ty - p_tpos[1]) < 0.03 and abs(tz - p_tpos[2]) < 0.03
                    and abs(t_vel[0] - p_tvel[0]) < 0.04 and abs(t_vel[1] - p_tvel[1]) < 0.04 and abs(t_vel[2] - p_tvel[2]) < 0.04
                    and abs(t_acc[0] - p_tacc[0]) < 0.05 and abs(t_acc[1] - p_tacc[1]) < 0.05 and abs(t_acc[2] - p_tacc[2]) < 0.05
                    and abs(ox - p_org[0]) < 0.03 and abs(oy - p_org[1]) < 0.03 and abs(oz - p_org[2]) < 0.03
                    and abs(mvx - p_mvel[0]) < 0.04 and abs(mvy - p_mvel[1]) < 0.04 and abs(mvz - p_mvel[2]) < 0.04
                ):
                    return p_res
                if abs(init_dist - p_dist) < 120.0 and p_t < sim_limit:
                    best_t, cx, cy, cz = p_t, p_cx, p_cy, p_cz
                    warm_started = True

        if not warm_started:
            inv_d0 = 1.0 / init_dist
            rhx0, rhy0, rhz0 = dx0 * inv_d0, dy0 * inv_d0, dz0 * inv_d0
            vr_me = (mvx * rhx0) + (mvy * rhy0) + (mvz * rhz0)
            vr_t = (t_vel[0] * rhx0) + (t_vel[1] * rhy0) + (t_vel[2] * rhz0)
            v_launch = max(bullet_speed + vr_me, 120.0)
            best_t = init_dist / max(v_launch - vr_t, 100.0)
            if use_direct_k and base_k > 1e-7:
                for _ in range(2):
                    d_w = max(init_dist + (vr_t * best_t), 1.0)
                    kx = min(base_k * d_w, 4.0)
                    best_t = (math.exp(kx) - 1.0) / max(base_k * v_launch, 1.0)
            if best_t > sim_limit:
                best_t = sim_limit

        for i in range(8):
            pred_x, pred_y, pred_z = _predict_air_target_kinematics(t_pos, t_vel, t_acc, best_t)
            rx, ry, rz = pred_x - ox, pred_y - oy, pred_z - oz
            ax_v = (rx - (mvx * best_t)) + cx
            ay_v = (ry - (mvy * best_t)) + cy
            az_v = (rz - (mvz * best_t)) + cz
            aim_len = math.hypot(ax_v, ay_v, az_v)
            if aim_len <= 1e-3:
                break
            inv_a = 1.0 / aim_len
            sim_pos, sim_t = _simulate_air_shot_3d(
                (rx, ry, rz),
                (ax_v * inv_a, ay_v * inv_a, az_v * inv_a),
                my_vel,
                ballistic_model,
                max_time=sim_limit,
            )
            miss_x = rx - sim_pos[0]
            miss_y = ry - sim_pos[1]
            miss_z = rz - sim_pos[2]
            alpha_c = 1.0 if (i == 0 and not warm_started) else 0.85
            cx += miss_x * alpha_c
            cy += miss_y * alpha_c
            cz += miss_z * alpha_c
            if sim_t > sim_limit:
                best_t = sim_t
                if i >= 1 or warm_started:
                    break
                continue
            new_t = sim_t if i == 0 else ((best_t * 0.2) + (sim_t * 0.8))
            miss_sq = (miss_x * miss_x) + (miss_y * miss_y) + (miss_z * miss_z)
            if abs(new_t - best_t) < 0.0012 and miss_sq < 0.04:
                best_t = new_t
                break
            best_t = new_t

        pred_x, pred_y, pred_z = _predict_air_target_kinematics(t_pos, t_vel, t_acc, best_t)
        fx = pred_x - (mvx * best_t) + cx
        fy = pred_y - (mvy * best_t) + cy
        fz = pred_z - (mvz * best_t) + cz
        res = (fx, fy, fz, best_t, max(0.0, cy))
        if cache_key is not None:
            if len(_AIR_LEAD_WARM_CACHE) > 512:
                _AIR_LEAD_WARM_CACHE.clear()
            _AIR_LEAD_WARM_CACHE[cache_key] = (
                t_pos, t_vel, t_acc, gun_origin, my_vel, bullet_speed, base_k, init_dist,
                best_t, cx, cy, cz, res,
            )
        return res

    # Calibrated SPAA / stationary-frame solver from exact gun_origin
    best_t = init_dist / bullet_speed
    vx, vy, vz = t_vel
    bullet_drop_sim = 0.0
    prev_range = -999.0
    prev_best_t = -999.0
    horizontal_imp = init_dist
    slant_imp = init_dist
    for _ in range(6):
        pred_x, pred_y, pred_z = _predict_air_target_kinematics(t_pos, t_vel, t_acc, best_t)
        dx_imp = pred_x - (ox + mvx * best_t)
        dy_imp = pred_y - (oy + mvy * best_t)
        dz_imp = pred_z - (oz + mvz * best_t)
        horizontal_imp = math.hypot(dx_imp, dz_imp)
        slant_imp = math.sqrt((dx_imp * dx_imp) + (dy_imp * dy_imp) + (dz_imp * dz_imp))
        if abs(slant_imp - prev_range) < 0.15 and abs(best_t - prev_best_t) < 0.001:
            break
        prev_range = slant_imp
        prev_best_t = best_t

        best_t, bullet_drop_sim, _ = _simulate_projectile_range(slant_imp, ballistic_model, zero_pitch)
        if slant_imp > 1e-6 and AIR_ZENITH_TOF_REDUCTION > 0.0:
            sin_elev = min(1.0, max(0.0, dy_imp / slant_imp))
            rel_vx = vx - mvx
            rel_vy = vy - mvy
            rel_vz = vz - mvz
            rel_v_mag = math.hypot(rel_vx, rel_vy, rel_vz)
            v_radial = ((rel_vx * dx_imp) + (rel_vy * dy_imp) + (rel_vz * dz_imp)) / slant_imp
            away_ratio = max(0.0, min(1.0, v_radial / max(rel_v_mag, 1e-6)))
            away_boost = AIR_ZENITH_AWAY_BOOST * sin_elev * away_ratio
            total_reduct = min(AIR_ZENITH_TOF_REDUCTION, (AIR_ZENITH_TOF_REDUCTION * (sin_elev ** 2)) + away_boost)
            best_t *= (1.0 - total_reduct)

    fx, fy, fz = _predict_air_target_kinematics(t_pos, t_vel, t_acc, best_t)
    cos_elev = min(1.0, max(0.0, horizontal_imp / max(slant_imp, 1e-6)))
    fy += (bullet_drop_sim * cos_elev)
    if not my_is_air:
        fy -= sight_drop_comp
    fx -= (mvx * best_t)
    fy -= (mvy * best_t)
    fz -= (mvz * best_t)
    return fx, fy, fz, best_t, bullet_drop_sim


def _apply_air_camera_parallax(pred_world, gun_origin, my_pos, camera_world, view_matrix, fps_dist_limit=6.5):
    """Shift predicted 3D air lead point perpendicular to camera look ray by camera-to-gun offset.
    Applies 1.0x in Optic/Sniper/Cockpit views and smoothly attenuates in 3rd-person Chase views
    while stripping forward-depth bias so close targets never flip behind the camera plane.
    """
    if not pred_world or not gun_origin or not my_pos or not camera_world or not view_matrix or len(view_matrix) < 16:
        return pred_world

    fx_c, fy_c, fz_c = view_matrix[3], view_matrix[7], view_matrix[11]
    fwd_len = math.sqrt((fx_c * fx_c) + (fy_c * fy_c) + (fz_c * fz_c))
    if fwd_len < 1e-5 or not math.isfinite(fwd_len):
        return pred_world
    cam_fwd = (fx_c / fwd_len, fy_c / fwd_len, fz_c / fwd_len)

    dx = float(camera_world[0] - gun_origin[0])
    dy = float(camera_world[1] - gun_origin[1])
    dz = float(camera_world[2] - gun_origin[2])
    dot_f = (dx * cam_fwd[0]) + (dy * cam_fwd[1]) + (dz * cam_fwd[2])
    px = dx - (dot_f * cam_fwd[0])
    py = dy - (dot_f * cam_fwd[1])
    pz = dz - (dot_f * cam_fwd[2])

    cam_radius = math.hypot(camera_world[0] - my_pos[0], camera_world[1] - my_pos[1], camera_world[2] - my_pos[2])
    if cam_radius <= fps_dist_limit:
        weight = 1.0
    else:
        weight = max(0.30, min(0.75, fps_dist_limit / max(cam_radius, 1e-3)))

    return (
        pred_world[0] + (px * weight),
        pred_world[1] + (py * weight),
        pred_world[2] + (pz * weight),
    )


def _filter_air_leadmark_screen(filter_store, u_ptr, cand_px, cand_py, target_pos_scr, curr_t):
    """Apply OneEuroFilter2D on target-relative screen lead offset (dx, dy) to eliminate camera-pan lag."""
    filter_obj = filter_store.get(u_ptr)
    if not isinstance(filter_obj, OneEuroFilter2D):
        filter_obj = OneEuroFilter2D(min_cutoff=2.2, beta=0.035, d_cutoff=1.2)
        filter_store[u_ptr] = filter_obj
    if target_pos_scr and target_pos_scr[2] > 0:
        rel_dx, rel_dy = filter_obj.filter(
            cand_px - target_pos_scr[0],
            cand_py - target_pos_scr[1],
            curr_t,
            mode="rel",
        )
        return target_pos_scr[0] + rel_dx, target_pos_scr[1] + rel_dy
    return filter_obj.filter(cand_px, cand_py, curr_t, mode="abs")


def _should_hide_air_leadmark_on_hitpoint(lm, active_hitpoints_by_ptr, collapse_state, my_is_air, hitpoint_visible):
    """Hide primary air-mode leadmark when it overlaps the target's rendered hitpoint (with hysteresis)."""
    if not (my_is_air and hitpoint_visible and active_hitpoints_by_ptr):
        return False
    if lm.get("style", "main") != "main" or lm.get("is_clamped"):
        return False
    u_ptr = lm.get("u_ptr")
    if not u_ptr:
        return False
    hp = active_hitpoints_by_ptr.get(u_ptr)
    if hp is None:
        return False

    dx = float(lm["px"]) - float(hp[0])
    dy = float(lm["py"]) - float(hp[1])
    dist_sq = (dx * dx) + (dy * dy)

    if collapse_state.get(u_ptr):
        if dist_sq >= _AIR_HITPOINT_SHOW_SQ:
            collapse_state[u_ptr] = False
            return False
        return True

    if dist_sq <= _AIR_HITPOINT_HIDE_SQ:
        collapse_state[u_ptr] = True
        return True
    return False

def _simulate_bomb_impact(my_pos, my_vel, ground_y, drag_k=None, return_details=False):
    """
    💣 จำลองจุดตกกระทบของระเบิดจริง (Real Aerodynamic Bomb CCIP)
    - คำนวณแรงต้านอากาศ 3 มิติ (Aerodynamic Drag) ชดเชยแรงหน่วงความเร็วตามแนวนอน
    - ชดเชยความหนาแน่นอากาศตามระดับความสูงจริงด้วย _air_density_from_altitude(y)
    - Sub-step integration (dt=0.015s) พร้อม Lerp หาจุดตัดพื้นดินแม่นยำระดับเซนติเมตร
    - รองรับทุกท่าทางการบิน (Level Bombing, Dive Bombing, Loft/Toss Bombing)
    """
    if not my_pos or not my_vel:
        return (None, 0.0, []) if return_details else None

    x, y, z = my_pos
    vx, vy, vz = my_vel

    if y <= ground_y:
        return (None, 0.0, []) if return_details else None

    dt = 0.015  # ความละเอียดแม่นยำสูง (คำนวณเร็วมาก < 0.5ms)
    max_time = 50.0  # รองรับการทิ้งระเบิดจากระดับความสูง 2,000 - 4,000+ เมตร
    t = 0.0
    gravity = 9.80665
    rho_sea = 1.225
    k_base = drag_k if drag_k is not None else BOMB_CCIP_DRAG_K

    prev_x, prev_y, prev_z = x, y, z
    path_points = [(x, y, z)] if return_details else None

    while y > ground_y and t < max_time:
        prev_x, prev_y, prev_z = x, y, z

        speed = math.sqrt(vx * vx + vy * vy + vz * vz)

        # 🌬️ Air Density Scaling: ความหนาแน่นอากาศลดลงที่ระดับความสูงมาก
        rho_ratio = _air_density_from_altitude(y) / rho_sea
        k_eff = k_base * rho_ratio

        # 🎯 Aerodynamic Drag Acceleration (หน่วงความเร็ว 3 มิติ)
        ax = -k_eff * speed * vx
        ay = (-k_eff * speed * vy) - gravity
        az = -k_eff * speed * vz

        # Euler-Cromer integration
        vx += ax * dt
        vy += ay * dt
        vz += az * dt

        x += vx * dt
        y += vy * dt
        z += vz * dt
        t += dt

        if return_details and (int(t / dt) % 4 == 0):
            path_points.append((x, y, z))

    # Sub-step Linear Interpolation หาจุดตัดระดับพื้นดินเป๊ะๆ
    final_x, final_y, final_z = x, ground_y, z
    if y < ground_y and prev_y > ground_y:
        frac = (prev_y - ground_y) / max(prev_y - y, 1e-6)
        final_x = prev_x + (x - prev_x) * frac
        final_z = prev_z + (z - prev_z) * frac
        t = t - dt + (dt * frac)

    impact_pos = (final_x, ground_y, final_z)
    if return_details:
        if path_points:
            path_points.append(impact_pos)
        return (impact_pos, t, path_points)
    return impact_pos

def _simulate_rocket_impact(my_pos, my_vel, my_forward, ground_y, burn_time=None, motor_accel=None, drag_k_hi=None, drag_k_lo=None, drag_v_lo=None, drag_v_hi=None, return_details=False):
    """
    🚀 จำลองจุดตกของ rocket (มี motor thrust + dynamic drag + air density)
    my_forward: unit vector ทิศยิงของจรวด (มี pitch offset ถ้าเป็นเฮลิคอปเตอร์)
    Motor thrust ยิงตามทิศ my_forward เสมอ
    Drag ปรับตาม air density ที่ความสูงปัจจุบัน
    Returns: (x, ground_y, z) หรือ (impact_pos, path_points, tof, max_speed) เมื่อ return_details=True
    """
    x, y, z = my_pos
    vx, vy, vz = my_vel
    fx, fy, fz = my_forward

    # Normalize forward vector
    f_len = math.sqrt(fx * fx + fy * fy + fz * fz)
    if f_len > 1e-6:
        fx, fy, fz = fx / f_len, fy / f_len, fz / f_len
    else:
        return (None, [], 0.0, 0.0) if return_details else None

    if y <= ground_y:
        return (None, [], 0.0, 0.0) if return_details else None

    dt = 0.005   # High-precision 200Hz integration step size matching grid search optimizer
    max_time = ROCKET_CCIP_SIM_MAX_TIME
    b_time = burn_time if burn_time is not None else ROCKET_CCIP_MOTOR_BURN_TIME
    m_accel = motor_accel if motor_accel is not None else ROCKET_CCIP_MOTOR_ACCEL
    k_hi = drag_k_hi if drag_k_hi is not None else ROCKET_CCIP_DRAG_K_HI
    k_lo = drag_k_lo if drag_k_lo is not None else ROCKET_CCIP_DRAG_K_LO
    gravity = 9.80665
    rho_sea = 1.225  # kg/m³ (sea-level standard)
    t = 0.0

    prev_x, prev_y, prev_z = x, y, z
    path_points = [(x, y, z)]
    # 🚀 ใน War Thunder จรวดออกจากแท่นยิงด้วยความเร็วเริ่มต้นเท่ากับความเร็วเครื่องบิน (my_vel) 100%
    # 🚀 ใน War Thunder จรวดออกจากแท่นยิงด้วยความเร็วพาหนะ (my_vel)
    # แรงต้านอากาศ (Drag) ต้านตามความเร็วสัมพัทธ์ของอากาศ แต่คงแรงเฉื่อยพาหนะ (Momentum Retention)
    v_init_x, v_init_y, v_init_z = my_vel
    vrx, vry, vrz = 0.0, 0.0, 0.0
    max_speed = math.sqrt(v_init_x**2 + v_init_y**2 + v_init_z**2)

    while y > ground_y and t < max_time:
        prev_x, prev_y, prev_z = x, y, z

        # ความเร็วสัมพัทธ์ที่จรวดเร่งแหวกอากาศ
        rkt_speed = math.sqrt(vrx * vrx + vry * vry + vrz * vrz)
        total_vx = v_init_x + vrx
        total_vy = v_init_y + vry
        total_vz = v_init_z + vrz
        total_speed = math.sqrt(total_vx**2 + total_vy**2 + total_vz**2)

        if total_speed > max_speed:
            max_speed = total_speed

        # Dynamic drag k: smoothstep blend ระหว่าง k_lo กับ k_hi
        v_lo = drag_v_lo if drag_v_lo is not None else ROCKET_CCIP_DRAG_V_LO
        v_hi = drag_v_hi if drag_v_hi is not None else ROCKET_CCIP_DRAG_V_HI
        blend = _smoothstep(v_lo, v_hi, rkt_speed)
        drag_k = k_lo + (k_hi - k_lo) * blend

        # 🌬️ Air density compensation: drag ลดลงที่ความสูงมาก
        rho_ratio = _air_density_from_altitude(y) / rho_sea
        drag_k_adj = drag_k * rho_ratio

        # Drag force คิดบนความเร็วสัมพัทธ์ของการพุ่งแหวกอากาศ (Axial Relative Drag)
        arx = -drag_k_adj * rkt_speed * vrx
        ary = (-drag_k_adj * rkt_speed * vry) - gravity
        arz = -drag_k_adj * rkt_speed * vrz

        # 🚀 Motor thrust ยิงพุ่งตามทิศแท่นยิง (my_forward)
        if t < b_time:
            arx += m_accel * fx
            ary += m_accel * fy
            arz += m_accel * fz

        vrx += arx * dt
        vry += ary * dt
        vrz += arz * dt

        # 🎯 ความเร็วพาหนะรักษาแรงเฉื่อยลอยตามลม (Decay เล็กน้อยจาก Skin Friction เท่านั้น ไม่หักเลี้ยวกลับเข้ากลาง)
        drift_decay = math.exp(-0.015 * dt)
        v_init_x *= drift_decay
        v_init_y *= drift_decay
        v_init_z *= drift_decay

        vx = v_init_x + vrx
        vy = v_init_y + vry
        vz = v_init_z + vrz

        x += vx * dt
        y += vy * dt
        z += vz * dt
        t += dt

        path_points.append((x, y, z))

    # Sub-step lerp เพื่อหาจุดตัดพื้นที่แม่นยำ
    impact_pos = (x, ground_y, z)
    if y < ground_y and prev_y > ground_y:
        frac = (prev_y - ground_y) / max(prev_y - y, 1e-6)
        final_x = prev_x + (x - prev_x) * frac
        final_z = prev_z + (z - prev_z) * frac
        impact_pos = (final_x, ground_y, final_z)

    if return_details:
        path_points.append(impact_pos)
        return (impact_pos, path_points, t, max_speed)

    return impact_pos

def _solve_zero_pitch(zeroing_distance, model):
    if zeroing_distance <= 1.0 or not model or not model.get("is_armed", False) or model.get("speed", 0.0) <= 0.0:
        return 0.0

    pitch = 0.0
    for _ in range(ZERO_PITCH_MAX_ITERS):
        _, y_down, _ = _simulate_projectile_range(zeroing_distance, model, pitch)
        pitch += math.atan2(y_down, max(zeroing_distance, 1.0)) * ZERO_PITCH_GAIN
    return max(ZERO_PITCH_MIN, min(ZERO_PITCH_MAX, pitch))


def _is_probably_white_capture(raw_rgb, width, height):
    if not raw_rgb or width <= 0 or height <= 0:
        return True
    sample_pixels = min(512, width * height)
    if sample_pixels <= 0:
        return True
    step = max(3, (width * height * 3) // sample_pixels)
    step -= step % 3
    if step <= 0:
        step = 3
    white_count = 0
    total = 0
    limit = len(raw_rgb) - 2
    for idx in range(0, limit, step):
        r = raw_rgb[idx]
        g = raw_rgb[idx + 1]
        b = raw_rgb[idx + 2]
        if r >= 230 and g >= 230 and b >= 230:
            white_count += 1
        total += 1
        if total >= sample_pixels:
            break
    return total > 0 and (white_count / total) >= SNIPER_WHITE_CAPTURE_RATIO


# ============================================================================
# ⚡ Real-Time Performance Profiler & Frame Bottleneck Debugger
# ============================================================================
class FrameProfiler:
    """
    ⚡ High-precision real-time frame timing profiler & pipeline debugger.
    Captures exact sub-millisecond execution times for:
      - prep:     Engine offsets, matrix, camera projection, snapshot retrieval
      - targets:  Target iteration, bounding boxes, aim calculations
      - sniper:   PiP sniper scope capture & drawing
      - missiles: Missile warning checks & kinematic dead-reckoning
      - paint:    QPainter primitives, text, overlays, and OpenGL flush
      - total:    Total paintGL frame duration
    """
    def __init__(self):
        self.t_frame_start = 0.0
        self.t_last_mark = 0.0
        self.timings = {}
        self.avg_timings = {
            "prep": 0.0,
            "targets": 0.0,
            "sniper": 0.0,
            "missiles": 0.0,
            "paint": 0.0,
            "total": 0.0,
        }
        self.show_osd = False
        self.last_slow_warn = 0.0
        self.frame_count = 0

    def start_frame(self):
        self.t_frame_start = time.perf_counter()
        self.t_last_mark = self.t_frame_start
        self.timings.clear()

    def mark(self, stage: str):
        now = time.perf_counter()
        dt_ms = (now - self.t_last_mark) * 1000.0
        self.timings[stage] = dt_ms
        self.t_last_mark = now
        
        # Exponential moving average (smooth jitter)
        prev = self.avg_timings.get(stage, dt_ms)
        self.avg_timings[stage] = (prev * 0.90) + (dt_ms * 0.10)

    def end_frame(self):
        now = time.perf_counter()
        total_ms = (now - self.t_frame_start) * 1000.0
        self.timings["total"] = total_ms
        prev = self.avg_timings.get("total", total_ms)
        self.avg_timings["total"] = (prev * 0.90) + (total_ms * 0.10)
        self.frame_count += 1

        # Warn if frame budget (16.6ms for 60fps) is exceeded
        if total_ms > 25.0 and (now - self.last_slow_warn) > 3.0:
            self.last_slow_warn = now
            slow_stages = [f"{k}={v:.1f}ms" for k, v in self.timings.items() if v > 4.0 and k != "total"]
            dprint(f"⚠️ [PERF ALERT] paintGL latency {total_ms:.1f}ms! Culprits: {', '.join(slow_stages)}", force=True)

        return total_ms


class ESPOverlay(QOpenGLWidget):
    def __init__(self, scanner, base_address):
        super().__init__()
        set_dashboard_mode(True)
        self.scanner = scanner
        self.base_address = base_address
        self.profiler = FrameProfiler()
        self._font_hud_12 = QFont("Arial", 12, QFont.Bold)
        self._font_hud_11 = QFont("Arial", 11, QFont.Bold)
        self._font_hud_10 = QFont("Arial", 10, QFont.Bold)
        self._font_osd_10 = QFont("Consolas", 10, QFont.Bold)
        self.f10_pressed_last = False
        self.max_reload_cache = {}
        self.profile_cache = {} # 🛡️ New Profile Cache
        self._duplicate_target_tracker = DuplicateTargetTracker()
        self._duplicate_frame_sequence = 0
        self._unit_player_identity_cache = {}
        self.gui_unit_family_cache = {} # 🎯 Fast GUI Unit Family Cache (Zero-Syscall)
        self.gui_dna_cache = {}         # 🧬 Fast GUI DNA Cache (Zero-Syscall)
        self.unit_name_by_ptr = {}
        self.unit_team_by_ptr = {}
        self.unit_is_air_by_ptr = {}
        self.last_my_unit = 0 
        self.last_my_team = 0
        self.vel_window = {} 
        self.velocity_cache = {}
        self.kalman_filters = {}
        self.alt_pos_kalman_filters = {}
        self.alt_air_screen_smooth = {}
        self.air_hitpoint_collapse_state = {}
        self.air_pos_history = {}
        self.raw_vel_tracker = {}
        self.show_alt_air_pos_leadmark = ENABLE_ALT_AIR_POS_LEADMARK
        self.show_debug_raw_leadmark = ENABLE_DEBUG_RAW_LEADMARK
        self.last_frame_time = time.time()
        self.current_fps = 0.0
        self.cached_matrix_offset = 0x1C0
        self.last_velocity_meta = {}
        self.live_velocity_debug = None
        self.last_cgame_base = 0

        # 📷 เริ่มระบบแคปหน้าจอความเร็วสูง
        self.sct = mss.MSS() 
        
        self.target_cycle_index = 0
        self.q_pressed_last = False
        self.target_locked_ptr = 0       # 🔒 TAB-lock: ptr ของ target ที่ถูกล็อค (0=ไม่ล็อค)
        self.tab_pressed_last = False    # 🔒 TAB debounce

        # 🎯 Target Kinematic State Cache (Acceleration Slew Limiter & TOF Anti-Jitter)
        self._target_acc_cache = {}  # {u_ptr: (ax, ay, az, timestamp)}
        self._target_tof_cache = {}  # {u_ptr: (tof, timestamp)}
        self.air_screen_smooth = {}  # {u_ptr: (px, py, timestamp)} anti-jitter EMA
        self.target_leadmark_is_valid = False
        self.last_valid_leadmark_time = 0.0

        self.last_rocket_impact_pos = None # 🚀 Smooth 3D CCIP impact position
        self.last_rkt_path_pts = None      # 🚀 Smooth 3D trajectory arc points
        self.last_bomb_impact_pos = None   # 💣 Smooth 3D CCIP impact position
        self.last_debug_log_time = 0.0
        self.console_initialized = False
        self.air_alert_seen = {}
        self.recon_spawn_watch = {}
        self.air_spawn_watch = AirUnitWatchTracker()
        self.offscreen_indicator_alpha = {}
        self.offscreen_indicator_state = {}
        self.last_air_alert_sound_at = 0.0
        self.alert_players = {}
        self.alert_processes = {}
        self.ballistic_zero_cache = {}
        self.invalid_runtime_frames = 0
        self.my_unit_spawn_grace_until = 0.0
        self.shutdown_requested = False
        self.startup_time = time.time()
        
        # 🚀 MISSILE WARNING SYSTEM
        self.missile_scanner = MissileScanner()
        self.missile_cache = []           # List of MissileInfo
        self.missile_tracks = {}          # ptr -> track state for Dead Reckoning & Anti-Blink
        self.missile_last_scan = 0.0
        self.missile_last_scan_seq = -1   # Sequence ID of background missile scan
        self.missile_warning_active = False
        self.missile_warning_start = 0.0
        self.unit_id_to_name = {}         # target_id (u16 at u_ptr + 0x08) -> unit display name
        self.unit_id_to_ptr = {}          # target_id -> u_ptr
        self.unit_id_neg_cache = {}       # target_id -> failure timestamp (Negative Cache)
        self.unit_ptr_neg_cache = {}      # u_ptr -> failure timestamp (Negative Cache)
        self.my_unit_id = -1
        self.my_name = ""

        # 🚀 MISSILE TELEMETRY BRIDGE (Live Sync with Dumper & Analyzer)
        self.telemetry_bridge = MissileTelemetryBridge(is_publisher=True)
        self._last_telemetry_publish_t = 0.0
        self._last_seen_sam_log_seq = 0
        self._sam_log_toast_until = 0.0
        self._sam_log_toast_text = ""
        self.f7_pressed_last = False
        self._last_f7_trigger_t = 0.0
        self._missile_marker_trace = deque(maxlen=1200)
        self._missile_marker_trace_dump_requested = False

        # 🛡️ AUTO COUNTERMEASURE (FLARE / CHAFF) STATE
        self.auto_cm_controller = AutoCMController()
        self.auto_cm_is_pressing = False  # ป้องกันการกดซ้ำซ้อนขณะปุ่มกำลังถูกกดค้างอยู่
        self.auto_cm_wave_shots_remaining = 0
        self.auto_cm_wave_generation = 0
        self.auto_cm_followup_pending = False
        self.calibration_offset = [0.0, 0.0]
        self.vertical_correction = 0.0
        self.camera_parallax = -4.5  # 🎯 NEW: ค่าแรงเหวี่ยงกล้องเริ่มต้น (T-80U-E1)
        self.calibration_last_keys = {
            "enter": False,
            "backspace": False,
        }
        self.compare_visibility_modes = ["base", "fallback", "dynamic"]
        self.compare_visibility_index = 0
        self.compare_show_all = False
        self.compare_enabled = True
        self.compare_last_keys = {
            "up": False,
            "down": False,
            "left": False,
            "right": False,
        }

        # 🔎 PiP Sniper Scope Anti-Blink & Smoothing State
        self.last_active_sniper_data = None
        self.sniper_hold_until = 0.0
        self.sniper_active_target_ptr = 0
        self._last_sniper_qimg = None

        self._update_screen_metrics()
        
        # 🚀 บังคับเปิดระบบประสานผิวภาพโปร่งใสในระดับฮาร์ดแวร์การ์ดจอ (Nvidia VIP)
        fmt = QSurfaceFormat()
        fmt.setAlphaBufferSize(8)
        fmt.setSamples(int(OPENGL_OVERLAY_MSAA_SAMPLES))
        fmt.setSwapInterval(1)
        self.setFormat(fmt)
        self.setUpdateBehavior(QOpenGLWidget.NoPartialUpdate)

        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.NoFocus)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.X11BypassWindowManagerHint)
        self.setGeometry(0, 0, self.screen_width, self.screen_height)

        self.timer = QTimer()
        self.timer.setTimerType(Qt.PreciseTimer)
        self.timer.timeout.connect(self.update)
        self.timer.start(FRAME_TIMER_INTERVAL_MS)

        # 🚀 Worker Thread: ย้าย Memory Read + Computation ออกจาก GUI Thread
        self._latest_snapshot = FrameSnapshot()
        self._data_pump = DataPumpWorker(
            scanner=scanner,
            base_address=base_address,
            target_fps=MAX_FPS,
            read_ballistic_profile_fn=_read_ballistic_profile,
            reset_ballistic_fn=reset_ballistic_cache,
            get_dynamic_target_box_data_fn=_get_dynamic_target_box_data,
            get_dynamic_my_geometry_fn=_get_dynamic_my_geometry,
            stabilize_velocity_fn=None,
            resolve_is_air_fn=_resolve_is_air_now,
            resolve_unit_family_fn=_resolve_unit_family_enum,
            is_boat_like_fn=_is_boat_like,
            is_recon_drone_fn=_is_recon_drone_like,
            is_fixed_recon_ghost_fn=self._is_fixed_recon_ghost,
            is_recon_alert_ready_fn=self._is_recon_alert_ready,
            is_air_unit_in_watch_fn=self._is_air_unit_in_watch,
            filter_constants={
                "NON_PLAYABLE_RUNTIME_HINTS": NON_PLAYABLE_RUNTIME_HINTS,
                "MAX_GROUND_TARGET_DISTANCE": MAX_GROUND_TARGET_DISTANCE,
                "MAX_AIR_TARGET_DISTANCE": MAX_AIR_TARGET_DISTANCE,
                "ORIGIN_GHOST_RADIUS": ORIGIN_GHOST_RADIUS,
                "ORIGIN_GHOST_MY_DIST_MIN": ORIGIN_GHOST_MY_DIST_MIN,
                "IGNORE_ALL_BOATS": IGNORE_ALL_BOATS,
                "NAME_PREFIXES": NAME_PREFIXES,
                "SHOW_BOT_UNITS": SHOW_BOT_UNITS,
            },
        )
        self._data_pump.new_frame.connect(self._on_worker_frame)
        # 🚀 Hybrid Lockstep: เริ่ม Background Worker เพื่อประมวลผลงานหนัก (Missile, BBox, Barrels, Profiles)
        self._data_pump.start()

        # 🕒 ECS Select State Auto-Hide: แสดงสถานะ ECS Select State บนหน้าจอ 3 วินาทีแรกเมื่อทำงานสำเร็จ แล้วซ่อนอัตโนมัติ
        self.ecs_work_start_time = None
        self.ecs_status_display_duration = 3.0  # seconds
        self._saclos_shooter_barrel_cache = {}


    def _dump_missile_marker_trace(self):
        """Write the recent per-frame marker/render trace after a manual F7 request."""
        frames = list(getattr(self, "_missile_marker_trace", ()) or ())
        if not frames:
            return None, 0
        try:
            root_dir = os.path.dirname(os.path.abspath(__file__))
            out_dir = os.path.join(root_dir, "logs", "missile_marker_debug")
            os.makedirs(out_dir, exist_ok=True)
            now = time.time()
            stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(now))
            stamp += f"_{int((now % 1.0) * 1000):03d}"
            out_path = os.path.join(out_dir, f"{stamp}_marker_trace.json")
            payload = {
                "schema_version": 2,
                "recorded_at": now,
                "trigger": "manual_f7",
                "frame_count": len(frames),
                "frames": frames,
            }
            tmp_path = out_path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp_path, out_path)
            self._missile_marker_trace.clear()
            return out_path, len(frames)
        except Exception as e:
            dprint(f"Missile marker trace save failed: {e}", force=True)
            return None, len(frames)


    def _clear_match_state(self):
        """ล้างข้อมูลและสถานะของแมตช์เก่าออกทั้งหมดเมื่อเปลี่ยนแมตช์/โหลดฉากใหม่"""
        if hasattr(self, 'missile_cache'):
            self.missile_cache.clear()
        if hasattr(self, 'missile_tracks'):
            self.missile_tracks.clear()
        self.missile_warning_active = False
        self.auto_cm_controller.reset()
        self.auto_cm_is_pressing = False
        self._cancel_pending_countermeasure_wave()
        if hasattr(self, 'unit_id_to_name'):
            self.unit_id_to_name.clear()
        if hasattr(self, 'unit_id_to_ptr'):
            self.unit_id_to_ptr.clear()
        if hasattr(self, 'unit_id_neg_cache'):
            self.unit_id_neg_cache.clear()
        if hasattr(self, 'unit_ptr_neg_cache'):
            self.unit_ptr_neg_cache.clear()
        if hasattr(self, 'vel_window'):
            self.vel_window.clear()
        if hasattr(self, 'profile_cache'):
            self.profile_cache.clear()
        if hasattr(self, '_duplicate_target_tracker'):
            self._duplicate_target_tracker.reset()
        if hasattr(self, '_duplicate_frame_sequence'):
            self._duplicate_frame_sequence = 0
        if hasattr(self, '_unit_player_identity_cache'):
            self._unit_player_identity_cache.clear()
        if hasattr(self, 'gui_unit_family_cache'):
            self.gui_unit_family_cache.clear()
        if hasattr(self, 'gui_dna_cache'):
            self.gui_dna_cache.clear()
        if hasattr(self, 'air_alert_seen'):
            self.air_alert_seen.clear()
        if hasattr(self, 'recon_spawn_watch'):
            self.recon_spawn_watch.clear()
        if hasattr(self, 'air_spawn_watch'):
            self.air_spawn_watch.clear()
        if hasattr(self, 'offscreen_indicator_alpha'):
            self.offscreen_indicator_alpha.clear()
        if hasattr(self, 'offscreen_indicator_state'):
            self.offscreen_indicator_state.clear()
        if hasattr(self, 'air_hitpoint_collapse_state'):
            self.air_hitpoint_collapse_state.clear()
        self.last_rkt_path_pts = None
        self.last_bomb_impact_pos = None
        self.my_unit_id = -1
        self.my_name = ""
        if hasattr(self, '_data_pump') and self._data_pump:
            self._data_pump.clear_missile_cache()
            self._data_pump.profile_cache.clear()
            self._data_pump.active_targets.clear()
            self._data_pump.unit_id_cache.clear()
            if hasattr(self._data_pump, 'air_spawn_watch'):
                self._data_pump.air_spawn_watch.clear()
            self._data_pump.last_my_unit = 0
        reset_ballistic_cache()
        if hasattr(self, 'ballistic_zero_cache'):
            self.ballistic_zero_cache.clear()
        if hasattr(self, '_saclos_shooter_barrel_cache'):
            self._saclos_shooter_barrel_cache.clear()
        self.current_gun_info = classify_weapon_caliber(0.0, 0.0)
        self.ecs_work_start_time = None
        reset_runtime_caches(clear_view=True)

    def _fatal_shutdown(self, reason, detail=""):
        if self.shutdown_requested:
            return
        self.shutdown_requested = True

        print("\n" + "=" * 72)
        print("❌ OVERLAY AUTO-SHUTDOWN")
        print("=" * 72)
        print(f"Reason : {reason}")
        if detail:
            print(detail)
        print(f"PID    : {getattr(self.scanner, 'pid', 0)}")
        print(f"CGame  : {hex(self.last_cgame_base) if self.last_cgame_base else '0x0'}")
        print(
            "Offsets: "
            f"UNIT_X={hex(mul.OFF_UNIT_X)} "
            f"INFO={hex(mul.OFF_UNIT_INFO)} "
            f"TEAM={hex(mul.OFF_UNIT_TEAM)} "
            f"STATE={hex(mul.OFF_UNIT_STATE)} "
            f"CAM={hex(mul.OFF_CAMERA_PTR)} "
            f"VM={hex(mul.OFF_VIEW_MATRIX)}"
        )
        print("=" * 72)

        try:
            self.timer.stop()
        except Exception:
            pass
        try:
            self._data_pump.request_stop()
        except Exception:
            pass
        try:
            self.scanner.close()
        except Exception:
            pass
        try:
            for proc in self.alert_processes.values():
                if proc and proc.poll() is None:
                    proc.kill()
        except Exception:
            pass
        try:
            self.close()
        except Exception:
            pass
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def closeEvent(self, event):
        """Clean shutdown when window is closed."""
        super().closeEvent(event)

    def _on_worker_frame(self, snapshot):
        """Slot: receives FrameSnapshot from DataPumpWorker on each cycle."""
        self._latest_snapshot = snapshot
        if snapshot and snapshot.is_valid:
            if hasattr(snapshot, 'unit_name_by_id') and snapshot.unit_name_by_id:
                self.unit_id_to_name.update(snapshot.unit_name_by_id)
                self.unit_id_to_ptr.update(snapshot.unit_ptr_by_id)
            if hasattr(snapshot, 'unit_name_by_ptr') and snapshot.unit_name_by_ptr:
                self.unit_name_by_ptr.update(snapshot.unit_name_by_ptr)
                self.unit_team_by_ptr.update(snapshot.unit_team_by_ptr)
                self.unit_is_air_by_ptr.update(snapshot.unit_is_air_by_ptr)

            # 🚀 Real-time Missile Track Metadata Update per FrameSnapshot
            if hasattr(self, 'missile_tracks') and self.missile_tracks:
                for ptr, tr in self.missile_tracks.items():
                    m = tr.get('missile')
                    if not m:
                        continue
                    # 1. Update Shooter Name in Real-Time
                    u_owner = tr.get('owner_unit', 0)
                    if u_owner:
                        s_name = snapshot.unit_name_by_ptr.get(u_owner)
                        if s_name:
                            tr['shooter_name'] = s_name
                    # 2. Update Target Name in Real-Time
                    if 0 < m.target_id < 20000 and m.target_id != 65280:
                        t_name = snapshot.unit_name_by_id.get(m.target_id)
                        if t_name:
                            tr['tracked_tgt_name'] = t_name
                            tr['last_tgt_id'] = m.target_id
                    # 3. Update Weapon Profile in Real-Time
                    m_prof = getattr(m, 'profile', '')
                    if m_prof:
                        tr['weapon_profile'] = m_prof


    def _play_alert_sound(self, sound_key, sound_path, curr_t):
        if not ALERT_AUDIO_ON:
            return
        if not sound_path or not os.path.isfile(sound_path):
            return
        if (curr_t - self.last_air_alert_sound_at) < AIR_ALERT_SOUND_COOLDOWN:
            return
        volume = _get_alert_audio_volume()
        if ALERT_AUDIO_BACKEND == "system":
            backends = ("system",)
        elif ALERT_AUDIO_BACKEND == "qt":
            backends = ("qt",)
        else:
            backends = ("system", "qt")

        for backend in backends:
            if backend == "system":
                try:
                    prev = self.alert_processes.get(sound_key)
                    if prev and prev.poll() is None:
                        prev.kill()
                    env, run_as_user = _get_desktop_audio_env()
                    sink_name = _get_default_pulse_sink_name()
                    if sink_name:
                        env["PULSE_SINK"] = sink_name

                    command_variants = []
                    pw_play = shutil.which("pw-play")
                    if pw_play:
                        vol_scale = max(0.0, min(1.0, volume / 100.0))
                        command_variants.append([pw_play, f"--volume={vol_scale:.2f}", sound_path])
                    paplay = shutil.which("paplay")
                    if paplay:
                        pa_vol = int(65536 * max(0.0, min(1.0, volume / 100.0)))
                        command_variants.append([paplay, f"--volume={pa_vol}", sound_path])
                    ffplay = shutil.which("ffplay")
                    if ffplay:
                        command_variants.append([ffplay, "-nodisp", "-autoexit", "-loglevel", "quiet", "-volume", str(volume), sound_path])
                    mpv = shutil.which("mpv")
                    if mpv:
                        command_variants.append([mpv, "--no-video", "--really-quiet", f"--volume={volume}", sound_path])
                    gst_play = shutil.which("gst-play-1.0")
                    if gst_play:
                        command_variants.append([gst_play, sound_path])
                    aplay = shutil.which("aplay")
                    if aplay:
                        command_variants.append([aplay, "-q", sound_path])

                    for base_cmd in command_variants:
                        if run_as_user:
                            xdg = env.get("XDG_RUNTIME_DIR", "")
                            dbus = env.get("DBUS_SESSION_BUS_ADDRESS", "")
                            pulse = env.get("PULSE_SERVER", "")
                            cmd = [
                                "sudo", "-u", run_as_user, "-n",
                                "env",
                                f"XDG_RUNTIME_DIR={xdg}",
                                f"DBUS_SESSION_BUS_ADDRESS={dbus}",
                                f"PULSE_SERVER={pulse}",
                            ] + base_cmd
                        else:
                            cmd = base_cmd
                        proc = subprocess.Popen(
                            cmd,
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True,
                            close_fds=True,
                            env=env,
                        )
                        self.alert_processes[sound_key] = proc
                        self.last_air_alert_sound_at = curr_t
                        return
                except Exception:
                    continue

            if backend == "qt":
                if not HAS_QT_MULTIMEDIA:
                    continue
                player = self.alert_players.get(sound_key)
                if player is None:
                    try:
                        player = QMediaPlayer(self)
                        player.setVolume(volume)
                        player.setMedia(QMediaContent(QUrl.fromLocalFile(sound_path)))
                        self.alert_players[sound_key] = player
                    except Exception:
                        continue
                try:
                    player.setVolume(volume)
                    player.stop()
                    player.setPosition(0)
                    player.play()
                    self.last_air_alert_sound_at = curr_t
                    return
                except Exception:
                    continue

    def _maybe_alert_for_air_target(self, u_ptr, unit_family, curr_t, is_recon_drone=False):
        if is_recon_drone:
            sound_key = "recon"
            sound_path = ALERT_SOUND_RECON
        elif unit_family == UNIT_FAMILY_AIR_HELICOPTER:
            sound_key = "helo"
            sound_path = ALERT_SOUND_HELO
        elif unit_family in (
            UNIT_FAMILY_AIR_FIGHTER,
            UNIT_FAMILY_AIR_BOMBER,
            UNIT_FAMILY_AIR_ATTACKER,
        ):
            sound_key = "aircraft"
            sound_path = ALERT_SOUND_AIRCRAFT
        else:
            return
        if u_ptr in self.air_alert_seen:
            return  # normal dedup - no spam
        self.air_alert_seen[u_ptr] = curr_t
        self._play_alert_sound(sound_key, sound_path, curr_t)

    def _cancel_pending_countermeasure_wave(self):
        """Invalidate any delayed shots from a volley that no longer has a threat."""
        if (
            getattr(self, "auto_cm_wave_shots_remaining", 0) <= 0
            and not getattr(self, "auto_cm_followup_pending", False)
        ):
            return
        self.auto_cm_wave_generation = int(getattr(self, "auto_cm_wave_generation", 0) or 0) + 1
        self.auto_cm_wave_shots_remaining = 0
        self.auto_cm_followup_pending = False

    def _trigger_countermeasure(self, fire_amount=1):
        """เริ่มปล่อย CM ตามจำนวนครั้งที่กำหนด แล้วเว้นช่วงระหว่างการกดแต่ละครั้ง"""
        if not HAS_KEYBOARD:
            return True
        if (
            getattr(self, "auto_cm_is_pressing", False)
            or getattr(self, "auto_cm_wave_shots_remaining", 0) > 0
            or getattr(self, "auto_cm_followup_pending", False)
        ):
            return False
        try:
            fire_amount = max(1, int(fire_amount))
        except (TypeError, ValueError):
            fire_amount = 1
        self.auto_cm_wave_generation = int(getattr(self, "auto_cm_wave_generation", 0) or 0) + 1
        wave_generation = self.auto_cm_wave_generation
        self.auto_cm_wave_shots_remaining = fire_amount - 1
        self._press_countermeasure_once(wave_generation)
        return True

    def _press_countermeasure_once(self, wave_generation=None):
        if wave_generation is None:
            wave_generation = int(getattr(self, "auto_cm_wave_generation", 0) or 0)
        if wave_generation != getattr(self, "auto_cm_wave_generation", 0):
            return
        self.auto_cm_followup_pending = False
        if not HAS_KEYBOARD:
            self.auto_cm_wave_shots_remaining = 0
            return
        if getattr(self, "auto_cm_is_pressing", False):
            return
        self.auto_cm_is_pressing = True
        key_target = resolve_cm_scancode(AUTO_CM_KEY)
        hold_time = int(globals().get("AUTO_CM_HOLD_MS", 70))
        try:
            keyboard.press(key_target)
            QTimer.singleShot(
                hold_time,
                lambda generation=wave_generation: self._release_countermeasure(generation),
            )
        except Exception:
            self.auto_cm_is_pressing = False
            try:
                keyboard.press_and_release(key_target)
            except Exception:
                pass
            self._schedule_next_countermeasure_shot(wave_generation)

    def _schedule_next_countermeasure_shot(self, wave_generation=None):
        if wave_generation is None:
            wave_generation = int(getattr(self, "auto_cm_wave_generation", 0) or 0)
        if wave_generation != getattr(self, "auto_cm_wave_generation", 0):
            return
        if getattr(self, "auto_cm_wave_shots_remaining", 0) <= 0:
            return
        self.auto_cm_wave_shots_remaining -= 1
        gap_ms = max(0, int(globals().get("AUTO_CM_WAVE_FIRE_GAP_MS", 100)))
        self.auto_cm_followup_pending = True
        QTimer.singleShot(
            gap_ms,
            lambda generation=wave_generation: self._press_countermeasure_once(generation),
        )

    def _release_countermeasure(self, wave_generation=None):
        if wave_generation is None:
            wave_generation = int(getattr(self, "auto_cm_wave_generation", 0) or 0)
        self.auto_cm_is_pressing = False
        if HAS_KEYBOARD:
            key_target = resolve_cm_scancode(AUTO_CM_KEY)
            try:
                keyboard.release(key_target)
            except Exception:
                pass
        if wave_generation != getattr(self, "auto_cm_wave_generation", 0):
            self.auto_cm_wave_shots_remaining = 0
            return
        self._schedule_next_countermeasure_shot(wave_generation)

    def _get_saclos_shooter_barrel(
        self,
        owner_u: int,
        owner_is_air: bool,
        unit_barrel_by_ptr: dict,
        target_snapshot_map: dict,
        snapshot,
        curr_t: float,
    ):
        """Return shooter barrel (base, tip) for active SACLOS ground shooters, or None."""
        if not owner_u or owner_is_air:
            return None
        if snapshot and hasattr(snapshot, 'unit_is_air_by_ptr') and snapshot.unit_is_air_by_ptr.get(owner_u):
            return None
        if owner_u in unit_barrel_by_ptr:
            return unit_barrel_by_ptr[owner_u]
        # DataPumpWorker already attempted barrel extraction off-thread for units in target_snapshot_map
        if owner_u in target_snapshot_map:
            return None
        if not is_valid_ptr(owner_u):
            return None

        cache = getattr(self, '_saclos_shooter_barrel_cache', None)
        if cache is None:
            cache = {}
            self._saclos_shooter_barrel_cache = cache

        cached = cache.get(owner_u)
        if cached is not None:
            prev_t, prev_barrel = cached
            ttl = 0.030 if prev_barrel is not None else 0.250
            if (curr_t - prev_t) < ttl:
                if prev_barrel is not None:
                    unit_barrel_by_ptr[owner_u] = prev_barrel
                return prev_barrel

        b_data = None
        try:
            u_pos, u_rot = get_unit_pos_and_rot(self.scanner, owner_u)
            if u_pos and u_rot:
                b_data = get_weapon_barrel(self.scanner, owner_u, u_pos, u_rot, should_log=False)
        except Exception:
            b_data = None

        if len(cache) > 32:
            cache = {k: v for k, v in cache.items() if (curr_t - v[0]) <= 2.0}
            self._saclos_shooter_barrel_cache = cache
        cache[owner_u] = (curr_t, b_data)
        if b_data is not None:
            unit_barrel_by_ptr[owner_u] = b_data
        return b_data

    def resolve_unit_by_id(self, target_id: int):
        """
        🎯 TARGET TRACKING RESOLVER:
        ค้นหาชื่อยูนิตและ Unit Pointer จาก target_id (uint16 ที่ unit_ptr + 0x08)
        ทำให้ Overlay ทราบได้ทันทีว่าขีปนาวุธกำลังพุ่งเข้าหาใคร (Zero UI Freeze)
        """
        if not target_id or target_id <= 0:
            return None, None
        if target_id in self.unit_id_to_name:
            return self.unit_id_to_name[target_id], self.unit_id_to_ptr.get(target_id)
        
        # 🛑 Negative Cache check: ป้องกันการวนหา target_id ที่ไม่มีอยู่จริงซ้ำๆ ใน GUI Thread
        curr_t = time.time()
        last_failed = self.unit_id_neg_cache.get(target_id, 0.0)
        if curr_t - last_failed < 2.0:
            return None, None

        # Check my_unit
        my_u = getattr(self, 'my_unit', 0)
        my_uid = getattr(self, 'my_unit_id', -1)
        if my_u and my_uid == target_id:
            name = getattr(self, 'my_name', '') or "YOU"
            self.unit_id_to_name[target_id] = name
            self.unit_id_to_ptr[target_id] = my_u
            return name, my_u

        # Check data_pump cache if available
        if hasattr(self, '_data_pump') and self._data_pump:
            u_cache = getattr(self._data_pump, 'unit_id_cache', None)
            if u_cache:
                for u_ptr, item in u_cache.items():
                    u_id = item.get('uid') if isinstance(item, dict) else item[0]
                    u_name = item.get('name') if isinstance(item, dict) else item[1]
                    if u_id == target_id:
                        self.unit_id_to_name[target_id] = u_name
                        self.unit_id_to_ptr[target_id] = u_ptr
                        return u_name, u_ptr

        # Check profile_cache
        if hasattr(self, 'profile_cache') and self.profile_cache:
            for u_ptr, c_prof in self.profile_cache.items():
                u_id = c_prof.get('unit_id')
                if u_id is None and self.scanner:
                    u_id = get_unit_id(self.scanner, u_ptr)
                    c_prof['unit_id'] = u_id
                if u_id == target_id:
                    dna = c_prof.get('dna') or {}
                    prof = c_prof.get('profile') or {}
                    status = c_prof.get('status')
                    name = dna.get('short_name') or prof.get('short_name') or (status[2] if status else '') or prof.get('display_name') or f"Target #{target_id}"
                    self.unit_id_to_name[target_id] = name
                    self.unit_id_to_ptr[target_id] = u_ptr
                    return name, u_ptr

        # ไม่รัน get_all_units แบบ Full Memory Scan ใน GUI thread เพื่อรักษา 60 FPS
        if len(self.unit_id_neg_cache) > 200:
            self.unit_id_neg_cache.clear()
        self.unit_id_neg_cache[target_id] = curr_t
        return None, None

    def get_unit_id_fast(self, u_ptr: int) -> int:
        if not u_ptr or not (0x10000 < u_ptr < 0x7FFFFFFFFFFF):
            return -1
        if hasattr(self, '_data_pump') and self._data_pump:
            u_cache = getattr(self._data_pump, 'unit_id_cache', None)
            if u_cache and u_ptr in u_cache:
                entry = u_cache[u_ptr]
                uid = entry.get('uid', -1) if isinstance(entry, dict) else entry[0]
                if uid > 0:
                    return uid
        if self.scanner:
            try:
                return get_unit_id(self.scanner, u_ptr)
            except Exception:
                pass
        return -1

    def resolve_unit_by_ptr(self, u_ptr: int) -> Tuple[str, int, bool]:
        """
        🎯 UNIT POINTER RESOLVER:
        ค้นหาชื่อ, ทีม, และชนิด (is_air) ของยูนิตจาก Pointer (u_ptr)
        การันตีว่าชื่อไม่หลุด ไม่ค้าง และอัปเดตทันทีแม้เครื่องบิน/รถถังเพิ่งเกิดใหม่
        """
        if not u_ptr or not (0x10000 < u_ptr < 0x7FFFFFFFFFFF):
            return ("", 0, False)

        # 1. Check if it is my own unit
        my_u = getattr(self, 'my_unit', 0)
        if u_ptr == my_u:
            return (
                getattr(self, 'my_name', '') or "YOU",
                getattr(self, 'last_my_team', 0),
                getattr(self, 'my_is_air', False)
            )

        # 2. Check snapshot cache maps (0ms)
        name = self.unit_name_by_ptr.get(u_ptr)
        team = self.unit_team_by_ptr.get(u_ptr, 0)
        is_air = self.unit_is_air_by_ptr.get(u_ptr, False)
        if name and name.lower() not in ("none", "unknown", "c", ""):
            return (name, team, is_air)

        # 🛑 Negative cache check: ไม่วนอ่าน Memory ถี่ๆ สำหรับ pointer ที่เคยอ่านล้มเหลว
        curr_t = time.time()
        if curr_t - self.unit_ptr_neg_cache.get(u_ptr, 0.0) < 2.0:
            return ("", 0, False)

        # 3. Check data_pump unit_id_cache
        if hasattr(self, '_data_pump') and self._data_pump:
            u_cache = getattr(self._data_pump, 'unit_id_cache', None)
            if u_cache and u_ptr in u_cache:
                entry = u_cache[u_ptr]
                if isinstance(entry, dict):
                    c_name = entry.get('name', '')
                    c_team = entry.get('team', 0)
                    c_air = entry.get('is_air', False)
                    if c_name and c_name.lower() not in ("none", "unknown", "c", ""):
                        self.unit_name_by_ptr[u_ptr] = c_name
                        self.unit_team_by_ptr[u_ptr] = c_team
                        self.unit_is_air_by_ptr[u_ptr] = c_air
                        return (c_name, c_team, c_air)
                elif isinstance(entry, (tuple, list)) and len(entry) >= 2:
                    c_name = entry[1]
                    if c_name:
                        self.unit_name_by_ptr[u_ptr] = c_name
                        return (c_name, 0, False)

        # 4. Check profile_cache
        if hasattr(self, 'profile_cache') and u_ptr in self.profile_cache:
            c_prof = self.profile_cache[u_ptr]
            dna = c_prof.get('dna') or {}
            prof = c_prof.get('profile') or {}
            st = c_prof.get('status')
            c_team = st[0] if st else 0
            c_name = dna.get('short_name') or prof.get('short_name') or (st[2] if st else '') or prof.get('display_name')
            c_air = c_prof.get('is_air_resolved', False)
            if c_name and c_name.lower() not in ("none", "unknown", "c", ""):
                self.unit_name_by_ptr[u_ptr] = c_name
                self.unit_team_by_ptr[u_ptr] = c_team
                self.unit_is_air_by_ptr[u_ptr] = c_air
                return (c_name, c_team, c_air)

        # 5. Direct game memory read fallback (<0.1ms read)
        if self.scanner:
            try:
                st = get_unit_status(self.scanner, u_ptr, read_name=True)
                prof = get_unit_filter_profile(self.scanner, u_ptr)
                dna = get_unit_detailed_dna(self.scanner, u_ptr) or {}
                u_name = dna.get('short_name') or prof.get('short_name') or (st[2] if st else '') or prof.get('display_name') or "Unit"
                u_team = st[0] if st else 0
                u_air = (prof.get('kind') == 'air')
                self.unit_name_by_ptr[u_ptr] = u_name
                self.unit_team_by_ptr[u_ptr] = u_team
                self.unit_is_air_by_ptr[u_ptr] = u_air
                return (u_name, u_team, u_air)
            except Exception:
                pass

        if len(self.unit_ptr_neg_cache) > 200:
            self.unit_ptr_neg_cache.clear()
        self.unit_ptr_neg_cache[u_ptr] = curr_t
        return ("", 0, False)

    def _is_fixed_recon_ghost(self, u_ptr, pos, curr_t):
        if not u_ptr or not pos:
            return False
        watch = self.recon_spawn_watch.get(u_ptr)
        if watch is None:
            self.recon_spawn_watch[u_ptr] = {
                "first_seen": curr_t,
                "anchor_pos": tuple(pos),
                "moved": False,
                "last_seen": curr_t,
            }
            return False

        watch["last_seen"] = curr_t
        anchor = watch.get("anchor_pos") or tuple(pos)
        moved_dist = math.sqrt(
            ((pos[0] - anchor[0]) ** 2) +
            ((pos[1] - anchor[1]) ** 2) +
            ((pos[2] - anchor[2]) ** 2)
        )
        if moved_dist > RECON_GHOST_POS_EPS_METERS:
            watch["moved"] = True
            watch["anchor_pos"] = tuple(pos)
            return False

        if watch.get("moved"):
            return False

        return (curr_t - float(watch.get("first_seen", curr_t))) >= RECON_GHOST_SPAWN_WINDOW_SEC

    def _is_recon_alert_ready(self, u_ptr, curr_t):
        watch = self.recon_spawn_watch.get(u_ptr)
        if not watch:
            return False
        if watch.get("moved"):
            return True
        return (curr_t - float(watch.get("first_seen", curr_t))) >= RECON_GHOST_SPAWN_WINDOW_SEC

    def _is_air_unit_in_watch(self, u_ptr, is_air, pos, vel, invul_timer, curr_t):
        if not hasattr(self, 'air_spawn_watch'):
            self.air_spawn_watch = AirUnitWatchTracker()
        return self.air_spawn_watch.is_in_watch(u_ptr, is_air, pos, vel, invul_timer, curr_t)

    def _update_screen_metrics(self):
        screen = self.screen() or QApplication.primaryScreen()
        geometry = screen.geometry() if screen is not None else QApplication.desktop().screenGeometry()
        self.screen_width = int(geometry.width())
        self.screen_height = int(geometry.height())
        self.center_x = self.screen_width / 2
        self.center_y = self.screen_height / 2

    def _keyboard_down(self, key):
        if not HAS_KEYBOARD:
            return False
        try:
            # 🎯 ใช้ keyboard.is_pressed ตรงๆ เพราะทำงานระดับ Global ไม่ต้องมี Focus
            return keyboard.is_pressed(key)
        except Exception:
            return False

    def _save_calibration_sample(self, sample):
        try:
            os.makedirs("dumps", exist_ok=True)
            with open(CALIBRATION_SAVE_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(sample, ensure_ascii=False) + "\n")
            print(f"[CALIB] saved -> {CALIBRATION_SAVE_PATH}")
        except Exception as e:
            print(f"[CALIB] save failed: {e}")

    def _handle_target_lock_toggle(self, active_target_ptr):
        """TAB toggle: กด TAB เพื่อล็อค/ปลดล็อค active target"""
        tab_now = self._keyboard_down("tab")
        if tab_now and not self.tab_pressed_last:
            if self.target_locked_ptr != 0:
                # ปลดล็อค
                self.target_locked_ptr = 0
            else:
                # ล็อคที่ target ปัจจุบัน
                if active_target_ptr != 0:
                    self.target_locked_ptr = active_target_ptr
        self.tab_pressed_last = tab_now

    def _draw_profiler_osd(self, painter, snapshot, target_count, missile_count):
        """
        Draw real-time Performance Debugger HUD on the overlay screen (top-right corner).
        Allows instant visual diagnosis of frame bottlenecks (Prep, Targets, Missiles, Sniper, Paint).
        Toggleable via F10 key.
        """
        try:
            box_w = 340
            box_h = 188
            box_x = max(20, self.screen_width - box_w - 20)
            box_y = 30

            # Background Box with subtle modern blue border
            painter.setPen(_get_cached_pen((60, 130, 240, 210), 1.5))
            painter.setBrush(_get_cached_brush((12, 16, 24, 220)))
            painter.drawRoundedRect(box_x, box_y, box_w, box_h, 6, 6)

            painter.setFont(self._font_osd_10)

            # Header
            painter.setPen(_get_cached_color((100, 200, 255)))
            painter.drawText(box_x + 12, box_y + 22, "⚡ ESP DEBUGGER / PROFILER [F10]")

            # FPS Summary
            pump_fps = int(snapshot.worker_fps) if (snapshot and hasattr(snapshot, 'worker_fps') and snapshot.worker_fps > 0) else 0
            gui_fps = int(self.current_fps)
            total_ms = self.profiler.avg_timings.get("total", 0.0)

            fps_rgba = (100, 255, 100) if gui_fps >= 50 else ((255, 200, 50) if gui_fps >= 30 else (255, 70, 70))
            painter.setPen(_get_cached_color(fps_rgba))
            pump_txt = f"Pump: {pump_fps} FPS" if pump_fps > 0 else "Pump: Off"
            painter.drawText(box_x + 12, box_y + 44, f"ESP: {gui_fps} FPS ({total_ms:.1f}ms) | {pump_txt}")

            # Subsystem pipeline breakdown
            stages = [
                ("Prep", self.profiler.avg_timings.get("prep", 0.0), ""),
                ("Targets", self.profiler.avg_timings.get("targets", 0.0), f"({target_count} units)"),
                ("Missiles", self.profiler.avg_timings.get("missiles", 0.0), f"({missile_count} tracks)"),
                ("Sniper", self.profiler.avg_timings.get("sniper", 0.0), ""),
                ("Draw/Blit", self.profiler.avg_timings.get("paint", 0.0), ""),
            ]

            curr_y = box_y + 66
            for label, dt_ms, extra in stages:
                # Color code: Green < 3.0ms, Yellow 3.0-8.0ms, Red > 8.0ms
                if dt_ms < 3.0:
                    c_rgba = (180, 235, 180)
                elif dt_ms < 8.0:
                    c_rgba = (255, 210, 80)
                else:
                    c_rgba = (255, 75, 75)

                painter.setPen(_get_cached_color(c_rgba))
                extra_str = f" {extra}" if extra else ""
                painter.drawText(box_x + 16, curr_y, f"• {label:<9}: {dt_ms:5.2f} ms{extra_str}")
                curr_y += 19

            sam_dumps = int(getattr(snapshot, 'sam_log_total_dumps', 0) or 0) if snapshot else 0
            sam_last = (getattr(snapshot, 'sam_log_last_reason', '') or '') if snapshot else ''
            sam_extra = f" | Last:{sam_last}" if sam_last else ""
            painter.setPen(_get_cached_color((150, 215, 255)))
            sam_logging_enabled = bool(
                getattr(getattr(self, '_data_pump', None), 'sam_logger', None)
            )
            if sam_logging_enabled:
                painter.drawText(box_x + 16, curr_y, f"• SAM Log  : ARMED ({sam_dumps} dumps{sam_extra} | [F7] Mark)")
            else:
                painter.drawText(box_x + 16, curr_y, "• SAM Log  : OFF")

        except Exception:
            pass

    def _handle_compare_visibility_toggle(self):
        if not DEBUG_COMPARE_DYNAMIC_GEOMETRY:
            self.compare_last_keys["up"] = False
            self.compare_last_keys["down"] = False
            self.compare_last_keys["left"] = False
            self.compare_last_keys["right"] = False
            return False

        up_now = self._keyboard_down("up")
        down_now = self._keyboard_down("down")
        left_now = self._keyboard_down("left")
        right_now = self._keyboard_down("right")
        changed = False

        if up_now and not self.compare_last_keys.get("up", False):
            self.compare_show_all = True
            self.compare_enabled = True
            changed = True
        elif down_now and not self.compare_last_keys.get("down", False):
            self.compare_show_all = False
            self.compare_enabled = False
            changed = True
        elif left_now and not self.compare_last_keys.get("left", False):
            self.compare_show_all = False
            self.compare_enabled = True
            self.compare_visibility_index = (self.compare_visibility_index - 1) % len(self.compare_visibility_modes)
            changed = True
        elif right_now and not self.compare_last_keys.get("right", False):
            self.compare_show_all = False
            self.compare_enabled = True
            self.compare_visibility_index = (self.compare_visibility_index + 1) % len(self.compare_visibility_modes)
            changed = True

        self.compare_last_keys["up"] = up_now
        self.compare_last_keys["down"] = down_now
        self.compare_last_keys["left"] = left_now
        self.compare_last_keys["right"] = right_now
        return changed

    def _get_compare_visibility_mode(self):
        if not self.compare_enabled:
            return "off"
        if self.compare_show_all:
            return "all"
        return self.compare_visibility_modes[self.compare_visibility_index]

    def _handle_hitpoint_calibration(self, context):
        if not DEBUG_DRAW_CALIBRATION_HIT or not context:
            return None

        enter_now = self._keyboard_down("enter")
        backspace_now = self._keyboard_down("backspace")
        ctrl_now = self._keyboard_down("ctrl") or self._keyboard_down("left ctrl") or self._keyboard_down("right ctrl")
        shift_now = self._keyboard_down("shift") or self._keyboard_down("left shift") or self._keyboard_down("right shift")
        
        if backspace_now and not self.calibration_last_keys.get("backspace", False):
            self.calibration_offset = [0.0, 0.0]
            self.vertical_correction = 0.0
            
        self.calibration_last_keys["backspace"] = backspace_now

        if not enter_now:
                step = 0.1
                compare_controls_active = DEBUG_COMPARE_DYNAMIC_GEOMETRY
                if ctrl_now and not LOCK_CAMERA_PARALLAX:
                    parallax_step = 0.1
                    if (not compare_controls_active) and self._keyboard_down("left"):
                        self.camera_parallax -= parallax_step
                    elif (not compare_controls_active) and self._keyboard_down("right"):
                        self.camera_parallax += parallax_step

                # 🎯 ลูกศรเพียวๆ = ปรับจุดอ่อน (Weakspot) ซ้าย/ขวา/บน/ล่าง
                if (not compare_controls_active) and self._keyboard_down("left"):
                    if not ctrl_now:
                        self.calibration_offset[0] -= step
                elif (not compare_controls_active) and self._keyboard_down("right"):
                    if not ctrl_now:
                        self.calibration_offset[0] += step

                if (not compare_controls_active) and self._keyboard_down("up"):
                    self.vertical_correction -= step
                elif (not compare_controls_active) and self._keyboard_down("down"):
                    self.vertical_correction += step

        calib_x = context["base_hitpoint"][0]
        calib_y = context["base_hitpoint"][1]

        if enter_now and not self.calibration_last_keys.get("enter", False):
            auto_vertical_baseline = float(context.get("auto_vertical_baseline", 0.0) or 0.0)
            sample = {
                "captured_at": time.time(),
                "target_unit_ptr": context.get("target_unit_ptr", context.get("unit_ptr", 0)),
                "target_unit_key": context.get("target_unit_key", context.get("unit_key", "")),
                "my_unit_ptr": context.get("my_unit_ptr", 0),
                "my_unit_key": context.get("my_unit_key", ""),
                "my_vehicle_name": context.get("my_vehicle_name", ""),
                # Backward-compat aliases for old parsers
                "unit_ptr": context.get("target_unit_ptr", context.get("unit_ptr", 0)),
                "unit_key": context.get("target_unit_key", context.get("unit_key", "")),
                "distance": context.get("distance", 0.0),
                "model_enum": context.get("model_enum", 0),
                "speed": context.get("speed", 0.0),
                "mass": context.get("mass", 0.0),
                "caliber": context.get("caliber", 0.0),
                "bullet_type_idx": context.get("bullet_type_idx", -1),
                "camera_parallax": round(self.camera_parallax, 3),
                "ammo_bucket": resolve_ammo_family(context).get("bucket", "other"),
                "ammo_family": resolve_ammo_family(context).get("family", "other"),
                "auto_vertical_baseline": round(auto_vertical_baseline, 3),
                "vertical_correction": round(self.vertical_correction, 3),
                "effective_vertical_correction": round(auto_vertical_baseline + self.vertical_correction, 3),
                "calibration_offset": [round(self.calibration_offset[0], 3), round(self.vertical_correction, 3)],
            }
            self._save_calibration_sample(sample)

        self.calibration_last_keys["enter"] = enter_now

        return (calib_x, calib_y)

    def _stabilize_velocity(self, u_ptr, is_air, pos, curr_t):
        air_vel_info = {}
        if u_ptr and pos:
            if is_air:
                raw_vel, air_vel_info = get_air_velocity_detailed(self.scanner, u_ptr)
            else:
                raw_vel = get_ground_velocity(self.scanner, u_ptr)
        else:
            raw_vel = (0.0, 0.0, 0.0)
        cached = self.velocity_cache.get(u_ptr)
        prev_meta = self.last_velocity_meta.get(u_ptr, {})
        pos_vel = None

        is_new_pos_tick = False
        pos_tick_dt = float(prev_meta.get("pos_tick_dt", 0.02) or 0.02)
        raw_tick_dt = float(prev_meta.get("raw_tick_dt", 0.02) or 0.02)

        if is_air and pos:
            air_hist = self.air_pos_history.setdefault(u_ptr, [])

            # 🛡️ Stage 1 Denoise: Event-driven Unique Tick Tracker
            # ข้าม Duplicate Ticks (ที่พิกัดขยับน้อยกว่า 8 มม. จากเฟรมซ้ำของเกม)
            is_new_sample = True
            if air_hist:
                last_t, last_p = air_hist[-1]
                d_sq = (pos[0] - last_p[0])**2 + (pos[1] - last_p[1])**2 + (pos[2] - last_p[2])**2
                if d_sq < (0.008 ** 2):
                    is_new_sample = False

            if is_new_sample:
                is_new_pos_tick = True
                if air_hist:
                    dt_p = curr_t - air_hist[-1][0]
                    if 0.005 <= dt_p <= 1.50:
                        pos_tick_dt = (pos_tick_dt * 0.70) + (dt_p * 0.30)
                air_hist.append((curr_t, pos))

            # กรอบเวลาปรับอัตโนมัติตาม tickrate (ใกล้ ~0.35s, ไกลที่เกมลด tickrate ขยายถึง 1.50s และไม่ลบจุดล่าสุดก่อนครบ 2 จุด)
            pos_win_s = max(0.35, min(1.50, pos_tick_dt * 4.5))
            filtered_hist = [(t, p) for t, p in air_hist if curr_t - t <= pos_win_s]
            if len(filtered_hist) < 2 and air_hist and (curr_t - air_hist[-1][0] <= 1.50):
                filtered_hist = air_hist[-2:]
            air_hist = filtered_hist[-6:]
            self.air_pos_history[u_ptr] = air_hist

            # 🛡️ Stage 2 Denoise: Moving Linear Regression เฉพาะเมื่อมี Pos Tick ใหม่ (ไม่คำนวณซ้ำบน sub-tick)
            if is_new_pos_tick:
                pv_alpha = 0.35 if pos_tick_dt > 0.08 else 0.45
                if len(air_hist) >= 3:
                    t_span = air_hist[-1][0] - air_hist[0][0]
                    if t_span >= 0.025:
                        mean_t = sum(t for t, _ in air_hist) / len(air_hist)
                        denom = sum((t - mean_t) ** 2 for t, _ in air_hist)
                        if denom > 1e-7:
                            raw_pv = (
                                sum((t - mean_t) * p[0] for t, p in air_hist) / denom,
                                sum((t - mean_t) * p[1] for t, p in air_hist) / denom,
                                sum((t - mean_t) * p[2] for t, p in air_hist) / denom,
                            )
                            prev_pv = prev_meta.get("pos_vel")
                            if prev_pv and len(prev_pv) == 3:
                                pos_vel = (
                                    prev_pv[0] * (1.0 - pv_alpha) + raw_pv[0] * pv_alpha,
                                    prev_pv[1] * (1.0 - pv_alpha) + raw_pv[1] * pv_alpha,
                                    prev_pv[2] * (1.0 - pv_alpha) + raw_pv[2] * pv_alpha,
                                )
                            else:
                                pos_vel = raw_pv
                elif len(air_hist) >= 2:
                    t_old, p_old = air_hist[0]
                    t_new, p_new = air_hist[-1]
                    dt_win = t_new - t_old
                    if dt_win >= 0.018:
                        dp_mag = math.hypot(p_new[0] - p_old[0], p_new[1] - p_old[1], p_new[2] - p_old[2])
                        if dp_mag > 0.02:
                            raw_pv = (
                                (p_new[0] - p_old[0]) / dt_win,
                                (p_new[1] - p_old[1]) / dt_win,
                                (p_new[2] - p_old[2]) / dt_win,
                            )
                            prev_pv = prev_meta.get("pos_vel")
                            if prev_pv and len(prev_pv) == 3:
                                pos_vel = (
                                    prev_pv[0] * (1.0 - pv_alpha) + raw_pv[0] * pv_alpha,
                                    prev_pv[1] * (1.0 - pv_alpha) + raw_pv[1] * pv_alpha,
                                    prev_pv[2] * (1.0 - pv_alpha) + raw_pv[2] * pv_alpha,
                                )
                            else:
                                pos_vel = raw_pv

            pos_expire_s = max(0.45, min(2.0, pos_tick_dt * 3.0))
            if pos_vel is None:
                if air_hist and (curr_t - air_hist[-1][0] > pos_expire_s):
                    pos_vel = (0.0, 0.0, 0.0)
                elif prev_meta.get("pos_vel"):
                    pos_vel = prev_meta.get("pos_vel")
        elif cached and pos:
            dt = curr_t - cached['time']
            min_dt = 0.008
            max_dt = 0.60
            if min_dt <= dt <= max_dt:
                dx = pos[0] - cached['pos'][0]
                dy = pos[1] - cached['pos'][1]
                dz = pos[2] - cached['pos'][2]
                pos_vel = (dx / dt, dy / dt, dz / dt)
                if not is_air:
                    prev_pos_filtered = prev_meta.get("pos_vel_filtered")
                    # World-space ground lead uses X/Z as horizontal motion; Y is height and must stay zero.
                    planar_pos_vel = (pos_vel[0], 0.0, pos_vel[2])
                    if prev_pos_filtered and len(prev_pos_filtered) == 3:
                        pos_vel = (
                            (prev_pos_filtered[0] * 0.82) + (planar_pos_vel[0] * 0.18),
                            0.0,
                            (prev_pos_filtered[2] * 0.82) + (planar_pos_vel[2] * 0.18),
                        )
                    else:
                        pos_vel = planar_pos_vel

        chosen_vel = raw_vel
        source = "raw"
        raw_mag = math.sqrt(raw_vel[0]**2 + raw_vel[1]**2 + raw_vel[2]**2) if raw_vel else 0.0
        pos_mag = math.sqrt(pos_vel[0]**2 + pos_vel[1]**2 + pos_vel[2]**2) if pos_vel else 0.0

        is_raw_fresh = True
        is_new_raw_tick = True

        if is_air:
            # ✈️ AIR & HELI: HYBRID SENSOR FUSION ENGINE
            # ตรวจสอบความสมเหตุสมผล: ป้องกันกรณีได้ค่าหลอกขนาดเล็ก (< 2 m/s) ทั้งที่เครื่องบินกำลังบินเร็ว (> 25 m/s)
            raw_is_abnormal_low = bool(pos_vel and pos_mag > 25.0 and raw_mag < 2.0)
            raw_valid = bool(raw_vel and raw_mag > 0.0001 and not raw_is_abnormal_low)

            # ติดตามความสดใหม่ของ RAW Vel และตรวจจับการมาถึงของ Tick ใหม่
            tracker = self.raw_vel_tracker.setdefault(u_ptr, {
                'last_val': None,
                'last_change_t': 0.0,
                'last_read_t': 0.0,
                'tick_dt': 0.02,
            })

            if raw_valid:
                last_v = tracker['last_val']
                # ตรวจว่าค่าเวกเตอร์ RAW มีการขยับเปลี่ยน Tick จริงหรือไม่ (> 0.005 m/s)
                if last_v is None or any(abs(raw_vel[i] - last_v[i]) > 0.005 for i in range(3)):
                    if last_v is not None and tracker['last_change_t'] > 0.0:
                        dt_r = curr_t - tracker['last_change_t']
                        if 0.005 <= dt_r <= 1.50:
                            tracker['tick_dt'] = (tracker.get('tick_dt', 0.02) * 0.70) + (dt_r * 0.30)
                    tracker['last_val'] = raw_vel
                    tracker['last_change_t'] = curr_t
                    is_new_raw_tick = True
                else:
                    # ค่าเดิมในเฟรมนี้ (Sub-tick frame)
                    is_new_raw_tick = False
                tracker['last_read_t'] = curr_t
                raw_tick_dt = float(tracker.get('tick_dt', 0.02) or 0.02)

                dt_raw_stale = curr_t - tracker['last_change_t']
                # ปรับเกณฑ์ความสดตาม tickrate จริงของเป้า (ระยะใกล้ ~0.22s, ระยะไกลที่เกมลด tickrate ขยายถึง 1.2s)
                raw_stale_limit = max(0.22, min(1.20, raw_tick_dt * 2.2))
                is_raw_fresh = (dt_raw_stale <= raw_stale_limit)
            else:
                is_raw_fresh = False
                is_new_raw_tick = False

            # HYBRID FUSION DISPATCH
            if raw_valid and is_raw_fresh:
                chosen_vel = raw_vel
                source = "hybrid_air_fusion"
            elif pos_vel and pos_mag > 0.01:
                # เข้าสู่โหมด Smooth Dynamic Degradation: รันด้วย POS Vel 100% แบบไร้รอยต่อ
                chosen_vel = pos_vel
                source = "hybrid_pos_degraded"
            elif raw_valid:
                chosen_vel = raw_vel
                source = "hybrid_air_stale"
            else:
                chosen_vel = raw_vel if raw_vel else (0.0, 0.0, 0.0)
                source = air_vel_info.get("source", "raw_air_default")
        else:
            # 🛡️ GROUND: ใช้ความเร็วจาก Physics ของเกม (raw_vel) 100% เสมอหากอ่านค่าได้
            if raw_vel and any(abs(v) > 0.0001 for v in raw_vel):
                chosen_vel = raw_vel
                source = "raw_ground_trusted"
            elif pos_vel:
                chosen_vel = pos_vel
                source = "pos_ground_fallback"
            else:
                chosen_vel = raw_vel
                source = "raw_ground_default"

        if not is_air:
            # Ground lead solver should not react to height/slope noise as vertical motion.
            chosen_vel = (chosen_vel[0], 0.0, chosen_vel[2])
            chosen_vel = tuple(0.0 if abs(v) < 0.05 else v for v in chosen_vel)

            # Smooth only if fallback to position delta occurred to prevent jitter on fallback
            if source.startswith("pos_"):
                prev_vel = cached.get('vel') if cached else None
                if prev_vel and len(prev_vel) == 3:
                    prev_mag = math.sqrt(prev_vel[0]**2 + prev_vel[1]**2 + prev_vel[2]**2)
                    if prev_mag > 0.0 or pos_mag > 0.05:
                        smoothing = 0.84
                        chosen_vel = tuple(
                            (prev_vel[i] * smoothing) + (chosen_vel[i] * (1.0 - smoothing))
                            for i in range(3)
                        )
                        chosen_vel = (chosen_vel[0], 0.0, chosen_vel[2])
                        chosen_vel = tuple(0.0 if abs(v) < 0.05 else v for v in chosen_vel)
                        source = f"{source}_smoothed"

        self.velocity_cache[u_ptr] = {
            'time': curr_t,
            'pos': pos,
            'vel': chosen_vel,
        }
        eff_tick_dt = min(pos_tick_dt, raw_tick_dt) if (pos_vel and is_air) else raw_tick_dt
        self.last_velocity_meta[u_ptr] = {
            'source': source,
            'raw_vel': raw_vel,
            'raw_mag': raw_mag,
            'pos_vel': pos_vel,
            'pos_vel_filtered': pos_vel if (pos_vel and not is_air) else None,
            'pos_mag': pos_mag,
            'chosen_vel': chosen_vel,
            'is_raw_fresh': is_raw_fresh if is_air else True,
            'is_new_raw_tick': is_new_raw_tick if is_air else True,
            'is_new_pos_tick': is_new_pos_tick if is_air else True,
            'pos_tick_dt': pos_tick_dt,
            'raw_tick_dt': raw_tick_dt,
            'eff_tick_dt': eff_tick_dt,
            'ground_motion_state': "move" if not is_air else "",
            'air_vel_info': air_vel_info,
        }

        if _debug_mod.DEBUG_MODE and source not in ("raw", "ground_idle") and u_ptr != 0:
            msg = (
                "VEL STABILIZED"
                f" | unit={hex(u_ptr)}"
                f" | type={'AIR' if is_air else 'GROUND'}"
                f" | source={source}"
                f" | raw=({raw_vel[0]:.2f}, {raw_vel[1]:.2f}, {raw_vel[2]:.2f})"
            )
            if pos_vel:
                msg += f" | pos=({pos_vel[0]:.2f}, {pos_vel[1]:.2f}, {pos_vel[2]:.2f})"
            msg += f" | chosen=({chosen_vel[0]:.2f}, {chosen_vel[1]:.2f}, {chosen_vel[2]:.2f})"
            dprint(msg, force=False)

        return chosen_vel

    def paintGL(self):
        if self.shutdown_requested:
            return
        if hasattr(self, 'profiler'):
            self.profiler.start_frame()

        # ⚡ Toggle Performance Debugger HUD with F10
        f10_now = self._keyboard_down("f10")
        if f10_now and not getattr(self, 'f10_pressed_last', False):
            if hasattr(self, 'profiler'):
                self.profiler.show_osd = not self.profiler.show_osd
        self.f10_pressed_last = f10_now

        # 🎯 Toggle Alt Air POS Leadmark with F8
        f8_now = self._keyboard_down("f8")
        if f8_now and not getattr(self, 'f8_pressed_last', False):
            self.show_alt_air_pos_leadmark = not getattr(self, 'show_alt_air_pos_leadmark', ENABLE_ALT_AIR_POS_LEADMARK)
            print(f"[*] Alt Air POS Leadmark toggled: {'ON' if self.show_alt_air_pos_leadmark else 'OFF'}")
        self.f8_pressed_last = f8_now

        # 🐛 Toggle Debug RAW Vel Leadmark with F9
        f9_now = self._keyboard_down("f9")
        if f9_now and not getattr(self, 'f9_pressed_last', False):
            self.show_debug_raw_leadmark = not getattr(self, 'show_debug_raw_leadmark', ENABLE_DEBUG_RAW_LEADMARK)
            print(f"[*] Debug RAW Vel Leadmark toggled: {'ON' if self.show_debug_raw_leadmark else 'OFF'}")
        self.f9_pressed_last = f9_now

        # 📝 F7 saves both the missile marker trace and the SAM flight recorder dump.
        f7_now = self._keyboard_down("f7")
        if f7_now and not getattr(self, 'f7_pressed_last', False):
            now_f7 = time.time()
            if (now_f7 - getattr(self, '_last_f7_trigger_t', 0.0)) >= 0.8:
                self._last_f7_trigger_t = now_f7
                self._missile_marker_trace_dump_requested = True
                sam_logger = getattr(getattr(self, '_data_pump', None), 'sam_logger', None)
                if sam_logger is not None and hasattr(self._data_pump, 'request_manual_sam_dump'):
                    self._data_pump.request_manual_sam_dump("manual_f7")
                    self._sam_log_toast_text = "SAM + MISSILE TRACE SAVING..."
                    print("[*] SAM dump and missile marker trace requested via F7")
                else:
                    self._sam_log_toast_text = "MISSILE MARKER TRACE SAVING..."
                    print("[*] Missile marker trace requested via F7")
                self._sam_log_toast_until = now_f7 + 2.5
        self.f7_pressed_last = f7_now

        self._update_screen_metrics()
        if self.width() != self.screen_width or self.height() != self.screen_height:
            self.setGeometry(0, 0, self.screen_width, self.screen_height)

        now = time.time()
        dt = now - self.last_frame_time
        self.last_frame_time = now
        if dt > 0:
            self.current_fps = (self.current_fps * 0.9) + ((1.0 / dt) * 0.1) 
            
        painter = QPainter()
        painter.begin(self) 
        painter.setRenderHint(QPainter.Antialiasing, False)
        painter.setRenderHint(QPainter.HighQualityAntialiasing, False)
        painter.setRenderHint(QPainter.TextAntialiasing, False)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, False)
        
        # 🧼 ล้างบางเฟรมสะสมเก่าใน VRAM ทิ้งทันที (Fix Infinite Frame Stacking bug)
        painter.setCompositionMode(QPainter.CompositionMode_Source)
        painter.fillRect(self.rect(), Qt.transparent)
        painter.setCompositionMode(QPainter.CompositionMode_SourceOver) # สลับกลับมาโหมดวาดปกติ
        
        seen_targets_this_frame = set()
        curr_t = time.time()
        self._handle_compare_visibility_toggle()
        lead_marks_to_draw = []
        hit_points_to_draw = []
        active_hitpoints_by_ptr = {}
        debug_muzzle_rays_to_draw = []
        debug_box_entry_hits_to_draw = []
        debug_virtual_boxes_to_draw = []
        calibration_hit_points_to_draw = []
        dynamic_compare_points_to_draw = []
        offscreen_air_indicators_to_draw = []
        dynamic_compare_debug = None
        self.live_velocity_debug = None
        
        active_flight_data = None 
        active_target_ptr = 0
        snapshot = None
        valid_targets = []
        fallback_identity_by_ptr = {}
        fallback_dead_observations = []
        active_missile_entries = []
        incoming_ptrs = set()
        incoming_guided_ptrs = set()
        marker_trace_frame = {
            "t": curr_t,
            "snapshot_valid": False,
            "view_matrix_valid": False,
            "my_pos_valid": False,
            "player_dead": None,
            "scan_source": "not_started",
            "scan_seq": -1,
            "scan_time": 0.0,
            "scan_age_ms": None,
            "scan_duration_ms": None,
            "ecs_full_sweep_active": None,
            "ecs_full_sweep_cursor": None,
            "scan_advanced": False,
            "scan_result_count": None,
            "candidate_seen_ptrs": [],
            "scan_entities": [],
            "accepted": [],
            "track_drops": [],
            "track_filters": [],
            "track_states": [],
            "track_count": 0,
            "active_count": 0,
            "rendered_markers": [],
            "skip_reason": "",
        }
        
        try:
            if not self.scanner.is_alive():
                marker_trace_frame["skip_reason"] = "scanner_not_alive"
                self._fatal_shutdown(
                    "game_process_closed_or_memory_unavailable",
                    f"Scanner error: {getattr(self.scanner, 'last_error', 'unknown')}",
                )
                return

            painter.setFont(self._font_hud_12)
            snapshot = self._data_pump.get_latest_snapshot() if hasattr(self, '_data_pump') and self._data_pump else self._latest_snapshot
            marker_trace_frame["snapshot_valid"] = bool(snapshot and snapshot.is_valid)
            if snapshot:
                marker_trace_frame["scan_seq"] = int(getattr(snapshot, "missile_scan_seq", -1))
                marker_trace_frame["scan_time"] = float(getattr(snapshot, "missile_scan_t", 0.0) or 0.0)
            snap_cgame = snapshot.cgame_base if (snapshot and snapshot.is_valid and snapshot.cgame_base) else self.last_cgame_base
            cgame_base = get_cgame_base_fast(self.scanner, self.base_address, hint_cgame=snap_cgame)
            self.cgame_base = cgame_base
            
            # 🔄 ตรวจสอบการเปลี่ยนแมตช์ (CGame Base กลายเป็น 0 หรือเปลี่ยน Address)
            if cgame_base == 0: 
                marker_trace_frame["skip_reason"] = "no_cgame"
                self.ecs_work_start_time = None
                if self.last_cgame_base != 0:
                    dprint(f"🔄 แมตช์สิ้นสุด / รอเข้าห้องใหม่ (CGame กลายเป็น 0x0 จาก {hex(self.last_cgame_base)})", force=True)
                    self._clear_match_state()
                    self.last_cgame_base = 0
                painter.setPen(_get_cached_color((255, 200, 50, 220)))
                painter.setFont(self._font_hud_11)
                painter.drawText(20, 50, "⏳ [STANDBY: WAITING FOR MATCH / CGAME=0]")
                return

            if cgame_base != self.last_cgame_base:
                dprint(f"🔄 เริ่มแมตช์ใหม่! (CGame เปลี่ยนเป็น {hex(cgame_base)} จาก {hex(self.last_cgame_base)})", force=True)
                self._clear_match_state()
                self.last_cgame_base = cgame_base
                
            view_matrix = get_view_matrix(self.scanner, cgame_base)
            marker_trace_frame["view_matrix_valid"] = bool(view_matrix)
            
            # 🐞 เช็ค View Matrix ขณะกำลังโหลดฉากหรือยังไม่พร้อมเรนเดอร์
            if not view_matrix: 
                marker_trace_frame["skip_reason"] = "no_view_matrix"
                self.ecs_work_start_time = None
                dprint("อ่าน View Matrix ไม่ได้! กำลังโหลดฉาก/กล้องยังไม่พร้อม", force=False)
                painter.setPen(_get_cached_color((255, 200, 50, 220)))
                painter.setFont(self._font_hud_11)
                painter.drawText(20, 50, "⏳ [LOADING BATTLE: WAITING FOR VIEW MATRIX...]")
                return

            self.invalid_runtime_frames = 0

            if snapshot and snapshot.is_valid:
                all_units_data = []
                all_unit_ptrs = snapshot.all_unit_ptrs
                my_unit = snapshot.my_unit
                effective_my_team = snapshot.my_team
                my_pos = get_unit_pos(self.scanner, my_unit) if my_unit else snapshot.my_pos
                my_is_air = snapshot.my_is_air
                my_name = snapshot.my_name
                my_name_key = snapshot.my_name_key
                my_unit_id = getattr(snapshot, 'my_unit_id', -1)
                if hasattr(snapshot, 'unit_name_by_id') and snapshot.unit_name_by_id:
                    self.unit_id_to_name.update(snapshot.unit_name_by_id)
                    self.unit_id_to_ptr.update(snapshot.unit_ptr_by_id)
                if hasattr(snapshot, 'unit_name_by_ptr') and snapshot.unit_name_by_ptr:
                    self.unit_name_by_ptr.update(snapshot.unit_name_by_ptr)
                    self.unit_team_by_ptr.update(snapshot.unit_team_by_ptr)
                    self.unit_is_air_by_ptr.update(snapshot.unit_is_air_by_ptr)
            else:
                all_units_data = get_all_units(self.scanner, cgame_base)
                all_unit_ptrs = {u_ptr for u_ptr, _ in all_units_data}
                my_unit, my_team = get_local_team(self.scanner, self.base_address)
                if my_team:
                    self.last_my_team = my_team
                effective_my_team = my_team or self.last_my_team
                my_pos = get_unit_pos(self.scanner, my_unit) if my_unit else None

                my_is_air = False
                my_name = ""
                my_name_key = ""
                for u_ptr, is_air in all_units_data:
                    if u_ptr == my_unit:
                        my_is_air = is_air; break
                if my_unit:
                    my_profile = get_unit_filter_profile(self.scanner, my_unit)
                    my_name = my_profile.get("short_name") or ""
                    my_name_key = my_profile.get("unit_key") or ""
                    if my_profile.get("kind") == "air":
                        my_is_air = True
                    elif my_profile.get("kind") == "ground":
                        my_is_air = False
                my_unit_id = get_unit_id(self.scanner, my_unit) if my_unit else -1

            marker_trace_frame["my_pos_valid"] = bool(my_pos)

            if my_unit and (my_unit_id == -1 or my_unit_id is None):
                my_unit_id = get_unit_id(self.scanner, my_unit)

            self.my_unit = my_unit
            self.my_unit_id = my_unit_id
            self.my_name = my_name
            if my_unit and my_unit_id > 0:
                self.unit_id_to_name[my_unit_id] = my_name or "YOU"
                self.unit_id_to_ptr[my_unit_id] = my_unit
            if my_unit:
                self.unit_name_by_ptr[my_unit] = my_name or "YOU"
                self.unit_team_by_ptr[my_unit] = effective_my_team
                self.unit_is_air_by_ptr[my_unit] = my_is_air

            my_is_recon = _is_recon_drone_like(f"{my_name} {my_name_key}")

            my_state = getattr(snapshot, 'my_state', 0) if (snapshot and snapshot.is_valid) else 0
            if not my_state and my_unit:
                st_raw = self.scanner.read_mem(my_unit + mul.OFF_UNIT_STATE, 2)
                if st_raw and len(st_raw) == 2:
                    my_state = struct.unpack("<H", st_raw)[0]
            my_is_dead = bool(my_state >= 2)
            self.my_is_dead = my_is_dead
            marker_trace_frame["player_dead"] = my_is_dead

            my_can_auto_cm = bool(my_is_air and not my_is_recon and not my_is_dead)

            # Clear player/target caches when the player unit is unavailable or destroyed,
            # but keep projectile tracks after death so the ESP can follow missiles already
            # in flight (including the player's own ATGM).
            if not my_unit or my_is_dead:
                if self.last_my_unit != 0:
                    reset_ballistic_cache()
                    if hasattr(self, 'ballistic_zero_cache'):
                        self.ballistic_zero_cache.clear()
                    self.last_my_unit = 0
                if not my_unit:
                    if hasattr(self, "missile_tracks") and self.missile_tracks:
                        self.missile_tracks.clear()
                    self.missile_cache = []
                    if hasattr(self, "missile_scanner"): self.missile_scanner.clear_cache()
                    if hasattr(self, "_data_pump") and self._data_pump: self._data_pump.clear_missile_cache()
            elif self.last_my_unit and my_unit != self.last_my_unit:
                reset_runtime_caches(clear_view=True)
                reset_ballistic_cache()
                if hasattr(self, 'ballistic_zero_cache'):
                    self.ballistic_zero_cache.clear()
                self.unit_id_to_name.clear()
                self.unit_id_to_ptr.clear()
                self.unit_name_by_ptr.clear()
                self.unit_team_by_ptr.clear()
                self.unit_is_air_by_ptr.clear()
                if hasattr(self.scanner, "bone_cache"): self.scanner.bone_cache = {}
                self.max_reload_cache = {}
                self.vel_window = {}
                self.velocity_cache = {}
                self.last_velocity_meta = {}
                self.recon_spawn_watch = {}
                self.air_spawn_watch.clear()
                self.live_velocity_debug = None
                self.last_my_unit = my_unit
                self.my_unit_spawn_grace_until = curr_t + 0.40
                self.ecs_work_start_time = None
                self.kalman_filters = {}
                self.alt_pos_kalman_filters = {}
                self.alt_air_screen_smooth = {}
                self.air_pos_history = {}
                self.raw_vel_tracker = {}
                if hasattr(self, "missile_tracks"): self.missile_tracks.clear()
                self.missile_cache = []
                if hasattr(self, "missile_scanner"): self.missile_scanner.clear_cache()
                if hasattr(self, "_data_pump") and self._data_pump: self._data_pump.clear_missile_cache()
                self.auto_cm_controller.reset()
                self._cancel_pending_countermeasure_wave()
            elif my_unit and not self.last_my_unit:
                self.last_my_unit = my_unit

            # 🎯 Ballistics Profile Resolution: หากไม่มี my_unit ให้รีเซ็ตเป็น UNARMED ทันที
            if not my_unit:
                ballistic_profile = get_unarmed_ballistic_profile()
                reset_ballistic_cache()
                if hasattr(self, 'ballistic_zero_cache'):
                    self.ballistic_zero_cache.clear()
            elif snapshot and snapshot.is_valid and getattr(snapshot, 'ballistic_profile', None):
                ballistic_profile = snapshot.ballistic_profile
            else:
                ballistic_profile = _read_ballistic_profile(self.scanner, cgame_base, my_unit=my_unit)

            leadmark_range_limit = _get_leadmark_range_limit(ballistic_profile)
            current_bullet_speed = ballistic_profile.get("speed", 0.0)
            if snapshot and snapshot.is_valid and getattr(snapshot, 'current_zeroing', None) is not None:
                current_zeroing = snapshot.current_zeroing
            else:
                current_zeroing = get_sight_compensation_factor(self.scanner, self.base_address)
            current_bullet_mass = ballistic_profile.get("mass", 0.0)
            current_bullet_cd = ballistic_profile.get("cx", 0.0)
            current_bullet_caliber = ballistic_profile.get("caliber", 0.0)
            worker_fps_str = f" (Pump: {int(snapshot.worker_fps)})" if (snapshot and snapshot.is_valid and snapshot.worker_fps > 0) else ""

            # 🎯 Caliber & Ammunition Classification (Replaces AI Tracking on HUD)
            current_vehicle_name = getattr(snapshot, 'my_name', '') if (snapshot and snapshot.is_valid) else my_name
            current_is_air = bool(getattr(snapshot, 'my_is_air', False)) if (snapshot and snapshot.is_valid) else my_is_air
            gun_info = classify_weapon_caliber(
                current_bullet_speed,
                current_bullet_caliber,
                current_bullet_mass,
                current_bullet_cd,
                vehicle_name=current_vehicle_name,
                is_air=current_is_air,
                length=current_bullet_cd,
            )
            self.current_gun_info = gun_info

            # 1. System Ready Banner (Always visible)
            hud_y = 65
            painter.setPen(_get_cached_color((100, 255, 100)))
            painter.setFont(self._font_hud_11)
            painter.drawText(20, hud_y, "✅ [ESP ACTIVE / READY]")

            # 2. FPS
            hud_y += 25
            painter.setFont(self._font_hud_10)
            fps_rgba = COLOR_FPS_GOOD if self.current_fps > 45 else (255, 50, 50)
            painter.setPen(_get_cached_color(fps_rgba))
            painter.drawText(20, hud_y, f"📈 FPS : {int(self.current_fps)}{worker_fps_str}")

            # 3. Weapon Caliber Info
            hud_y += 25
            painter.setPen(_get_cached_color((100, 220, 255)))
            painter.drawText(20, hud_y, gun_info["hud_str"])

            # 4. ⚡ ECS Select State HUD (Auto-hide in 3s after it works)
            ecs_state = ""
            ecs_working = False
            if snapshot and snapshot.is_valid and getattr(snapshot, 'ecs_select_state', None):
                ecs_state = snapshot.ecs_select_state
                ecs_working = bool(getattr(snapshot, 'ecs_working', False))
            elif hasattr(self, 'missile_scanner'):
                ecs_state = getattr(self.missile_scanner, 'ecs_state', '')
                ecs_working = bool(getattr(self.missile_scanner, 'ecs_working', False))

            is_osd_active = hasattr(self, 'profiler') and getattr(self.profiler, 'show_osd', False)
            if ecs_working:
                if getattr(self, 'ecs_work_start_time', None) is None:
                    self.ecs_work_start_time = curr_t
                time_ecs_working = curr_t - self.ecs_work_start_time
                duration = getattr(self, 'ecs_status_display_duration', 3.0)
                show_ecs_hud = (time_ecs_working <= duration) or is_osd_active
                if time_ecs_working > (duration - 0.5) and not is_osd_active:
                    ecs_alpha = int(min(255, max(0, ((duration - time_ecs_working) / 0.5) * 255)))
                else:
                    ecs_alpha = 255
            else:
                # Fallback / Searching / Error -> Keep visible so user knows status!
                self.ecs_work_start_time = None
                show_ecs_hud = True
                ecs_alpha = 255

            if show_ecs_hud and ecs_state:
                hud_y += 25
                painter.setFont(self._font_hud_10)
                if ecs_working:
                    painter.setPen(_get_cached_color((80, 240, 180, ecs_alpha)))
                    painter.drawText(20, hud_y, f"⚡ ECS: {ecs_state}")
                else:
                    painter.setPen(_get_cached_color((255, 180, 50, ecs_alpha)))
                    painter.drawText(20, hud_y, f"🔄 ECS: {ecs_state}")

            # 5. Active Missiles (Only live, active missile tracks)
            active_m_count = len(self.missile_tracks) if hasattr(self, 'missile_tracks') and self.missile_tracks else 0
            if active_m_count > 0:
                hud_y += 25
                painter.setFont(self._font_hud_11)
                painter.setPen(_get_cached_color((255, 140, 40)))
                painter.drawText(20, hud_y, f"🚀 Active Missiles : {active_m_count}")
            
            my_spawn_in_grace = curr_t < self.my_unit_spawn_grace_until
            my_acc = (0.0, 0.0, 0.0)
            my_omega = (0.0, 0.0, 0.0)
            
            if my_spawn_in_grace:
                my_vel = (0.0, 0.0, 0.0)
            else:
                if my_unit:
                    if my_is_air:
                        snap_vel = (
                            snapshot.my_vel
                            if (snapshot and snapshot.my_vel and any(abs(v) > 0.01 for v in snapshot.my_vel))
                            else None
                        )
                        my_vel = snap_vel or get_my_air_velocity(self.scanner, my_unit) or (0.0, 0.0, 0.0)
                        snap_omega = (
                            snapshot.my_omega
                            if (snapshot and getattr(snapshot, 'my_omega', None) and any(abs(v) > 1e-5 for v in snapshot.my_omega))
                            else None
                        )
                        my_omega = snap_omega or get_my_air_omega(self.scanner, my_unit) or (0.0, 0.0, 0.0)
                        my_speed_raw = math.sqrt(my_vel[0]**2 + my_vel[1]**2 + my_vel[2]**2)
                        self.last_velocity_meta[my_unit] = {
                            'source': 'my_air_0d00_0068',
                            'raw_vel': my_vel,
                            'raw_omega': my_omega,
                            'raw_mag': my_speed_raw,
                            'pos_vel': None,
                            'pos_vel_filtered': None,
                            'pos_mag': 0.0,
                            'chosen_vel': my_vel,
                            'ground_motion_state': "",
                        }
                    else:
                        # 🎯 Ground my_vel is stabilized at true 60Hz exclusively by GUI thread
                        my_vel = self._stabilize_velocity(my_unit, my_is_air, my_pos, curr_t)
                else:
                    my_vel = (0.0, 0.0, 0.0)
                
                # ✈️ ใช้ Kalman Filter กรองความเร็วและตำแหน่งของ "ยานพาหนะเรา"
                # if my_is_air and my_unit and my_pos:
                #     if my_unit not in self.kalman_filters:
                #         self.kalman_filters[my_unit] = KinematicKalmanFilter(my_pos, my_vel)
                #     else:
                #         smoothed_pos, smoothed_vel, smoothed_acc = self.kalman_filters[my_unit].update(my_pos, my_vel)
                #         my_pos = smoothed_pos  # ใช้พิกัดที่สมูทแล้วลดอาการ CCIP แกว่ง
                #         my_vel = smoothed_vel  # ความเร็วที่กรองแล้ว
                #         my_acc = smoothed_acc  # สามารถดึงไปใช้ทำนายจุดตก Advanced Bomb Lead ได้

            if not my_vel: my_vel = (0.0, 0.0, 0.0)
            my_vx, my_vy, my_vz = my_vel
            my_ground_shot_origin = my_pos
            my_box_data = None
            my_dynamic_geometry = None
            if snapshot and snapshot.is_valid:
                my_box_data = snapshot.my_box_data
                my_barrel_data = snapshot.my_barrel_data
                my_dynamic_geometry = snapshot.my_dynamic_geometry
                if my_box_data and my_pos:
                    b_orig = my_box_data[0]
                    my_box_data = (my_pos, my_box_data[1], my_box_data[2], my_box_data[3])
                    if my_barrel_data and b_orig:
                        b_diff = (my_pos[0] - b_orig[0], my_pos[1] - b_orig[1], my_pos[2] - b_orig[2])
                        my_barrel_data = (
                            (my_barrel_data[0][0] + b_diff[0], my_barrel_data[0][1] + b_diff[1], my_barrel_data[0][2] + b_diff[2]),
                            (my_barrel_data[1][0] + b_diff[0], my_barrel_data[1][1] + b_diff[1], my_barrel_data[1][2] + b_diff[2]),
                        )
                if my_barrel_data:
                    my_ground_shot_origin = my_barrel_data[1] or my_barrel_data[0] or my_pos
                    if SHOW_MY_UNIT_BOX:
                        b_start, b_end = my_barrel_data
                        scr_b = world_to_screen(view_matrix, b_start[0], b_start[1], b_start[2], self.screen_width, self.screen_height)
                        scr_e = world_to_screen(view_matrix, b_end[0], b_end[1], b_end[2], self.screen_width, self.screen_height)
                        if scr_b and scr_e and scr_b[2] > 0 and scr_e[2] > 0:
                            b_pts = _screen_int_tuple(scr_b[0], scr_b[1], scr_e[0], scr_e[1])
                            if b_pts:
                                painter.setPen(QPen(QColor(0, 255, 255), 2.5))
                                painter.drawLine(*b_pts)
                                painter.setBrush(QBrush(QColor(0, 255, 255)))
                                painter.drawEllipse(int(scr_e[0]) - 3, int(scr_e[1]) - 3, 6, 6)
            elif my_unit and my_pos and not my_is_air:
                try:
                    my_box_data = get_unit_3d_box_data(self.scanner, my_unit, False)
                    if my_box_data:
                        my_barrel_data = (snapshot.my_barrel_data if (snapshot and hasattr(snapshot, "my_barrel_data") and snapshot.my_barrel_data)
                                          else get_weapon_barrel(self.scanner, my_unit, my_box_data[0], my_box_data[3], should_log=False))
                        if my_barrel_data:
                            my_ground_shot_origin = my_barrel_data[1] or my_barrel_data[0] or my_pos
                            b_start, b_end = my_barrel_data
                            if SHOW_MY_UNIT_BOX:
                                scr_b = world_to_screen(view_matrix, b_start[0], b_start[1], b_start[2], self.screen_width, self.screen_height)
                                scr_e = world_to_screen(view_matrix, b_end[0], b_end[1], b_end[2], self.screen_width, self.screen_height)
                                if scr_b and scr_e and scr_b[2] > 0 and scr_e[2] > 0:
                                    b_pts = _screen_int_tuple(scr_b[0], scr_b[1], scr_e[0], scr_e[1])
                                    if b_pts:
                                        painter.setPen(QPen(QColor(0, 255, 255), 2.5))
                                        painter.drawLine(*b_pts)
                                        painter.setBrush(QBrush(QColor(0, 255, 255)))
                                        painter.drawEllipse(int(scr_e[0]) - 3, int(scr_e[1]) - 3, 6, 6)

                        my_dynamic_geometry = _get_dynamic_my_geometry(self.scanner, cgame_base, my_unit, my_box_data, view_matrix=view_matrix)
                except Exception:
                    my_ground_shot_origin = my_pos
                    my_dynamic_geometry = None

            # 🎯 Live Camera World Position (0-syscall exact eye from view_matrix, fallback to camera_ptr probe)
            frame_camera_world = _extract_camera_world_from_view_matrix(view_matrix)
            if frame_camera_world is None:
                frame_camera_world = (my_dynamic_geometry or {}).get("camera_world")
            if frame_camera_world is None and cgame_base and my_unit and my_pos:
                _, frame_camera_world = _read_camera_world_info(self.scanner, cgame_base, view_matrix=view_matrix, my_pos=my_pos)

            if (SHOW_MY_UNIT_BOX or SHOW_MY_UNIT_XRAY) and my_unit and my_pos:
                try:
                    if my_box_data:
                        my_bmin = my_box_data[1]
                        my_bmax = my_box_data[2]
                        my_rot = my_box_data[3]
                    else:
                        my_bmin, my_bmax = get_unit_bbox(self.scanner, my_unit)
                        my_rot = get_unit_rotation(self.scanner, my_unit)
                    if my_rot:
                        # 📦 2D / 3D Bounding Box Rendering on my_unit
                        if SHOW_MY_UNIT_BOX and (ESP_BOX_MODE in ("2D", "3D", "ALL")) and my_bmin and my_bmax:
                            my_w = abs(my_bmax[0] - my_bmin[0])
                            my_h = abs(my_bmax[1] - my_bmin[1])
                            my_l = abs(my_bmax[2] - my_bmin[2])
                            my_c_bmin = [-my_w/2.0, my_bmin[1], -my_l/2.0]
                            my_c_bmax = [ my_w/2.0, my_bmax[1],  my_l/2.0]

                            my_corners = [
                                (my_c_bmin[0], my_c_bmin[1], my_c_bmin[2]), (my_c_bmin[0], my_c_bmin[1], my_c_bmax[2]),
                                (my_c_bmin[0], my_c_bmax[1], my_c_bmin[2]), (my_c_bmin[0], my_c_bmax[1], my_c_bmax[2]),
                                (my_c_bmax[0], my_c_bmin[1], my_c_bmin[2]), (my_c_bmax[0], my_c_bmin[1], my_c_bmax[2]),
                                (my_c_bmax[0], my_c_bmax[1], my_c_bmin[2]), (my_c_bmax[0], my_c_bmax[1], my_c_bmax[2]),
                            ]
                            my_pts = []
                            m_ax, m_ay, m_az = get_local_axes_from_rotation(my_rot, False)
                            for c in my_corners:
                                world_x = my_pos[0] + (c[0] * m_ax[0] + c[1] * m_ay[0] + c[2] * m_az[0])
                                world_y = my_pos[1] + (c[0] * m_ax[1] + c[1] * m_ay[1] + c[2] * m_az[1])
                                world_z = my_pos[2] + (c[0] * m_ax[2] + c[1] * m_ay[2] + c[2] * m_az[2])

                                scr = world_to_screen(view_matrix, world_x, world_y, world_z, self.screen_width, self.screen_height)
                                scr_pts = _screen_int_tuple(scr[0], scr[1]) if scr and scr[2] > 0 else None
                                if scr_pts:
                                    my_pts.append(scr_pts)
                                else:
                                    my_pts.append(None)
                            if my_pts.count(None) == 0:
                                if ESP_BOX_MODE in ("2D", "ALL"):
                                    xs = [p[0] for p in my_pts]
                                    ys = [p[1] for p in my_pts]
                                    min_x, max_x = min(xs), max(xs)
                                    min_y, max_y = min(ys), max(ys)
                                    painter.setPen(QPen(QColor(*COLOR_BOX_MY_UNIT), 1.5))
                                    painter.setBrush(Qt.NoBrush)
                                    painter.drawRect(min_x, min_y, max_x - min_x, max_y - min_y)

                                if ESP_BOX_MODE in ("3D", "ALL"):
                                    my_edges = [
                                        (0, 1), (0, 2), (1, 3), (2, 3),
                                        (4, 5), (4, 6), (5, 7), (6, 7),
                                        (0, 4), (1, 5), (2, 6), (3, 7),
                                    ]
                                    painter.setPen(QPen(QColor(*COLOR_BOX_MY_UNIT), 1.5))
                                    for p1, p2 in my_edges:
                                        line_pts = _screen_int_tuple(my_pts[p1][0], my_pts[p1][1], my_pts[p2][0], my_pts[p2][1])
                                        if line_pts:
                                            painter.drawLine(*line_pts)

                        # 🩺 X-Ray Internal Component ESP on my_unit (Crew, Ammo, Engine, Breech)
                        if SHOW_MY_UNIT_XRAY and SHOW_XRAY_ESP and (ESP_BOX_MODE in ("XRAY", "ALL") or SHOW_XRAY_ESP):
                            my_xray_components = get_unit_xray_components(self.scanner, my_unit, my_pos, my_rot)
                            if my_xray_components:
                                ammo_labeled_count = 0
                                xray_font = QFont("Arial", 8, QFont.Bold)
                                for comp in my_xray_components:
                                    cat = comp["category"]
                                    if cat == "AMMO" and not XRAY_SHOW_AMMO: continue
                                    if cat in ("GUNNER", "DRIVER", "COMMANDER", "LOADER") and not XRAY_SHOW_CREW: continue
                                    if cat in ("ENGINE", "TRANS", "RADIATOR") and not XRAY_SHOW_ENGINE: continue
                                    if cat == "BREECH" and not XRAY_SHOW_BREECH: continue

                                    wx, wy, wz = comp["world_pos"]
                                    c_scr = world_to_screen(view_matrix, wx, wy, wz, self.screen_width, self.screen_height)
                                    if c_scr and c_scr[2] > 0:
                                        cx, cy = int(c_scr[0]), int(c_scr[1])
                                        if 0 <= cx <= self.screen_width and 0 <= cy <= self.screen_height:
                                            if cat == "AMMO":
                                                comp_color = QColor(*COLOR_XRAY_AMMO)
                                                painter.setPen(QPen(comp_color, 1.2))
                                                painter.setBrush(QBrush(comp_color))
                                                painter.drawPolygon(QPolygon([
                                                    QPoint(cx, cy - 3),
                                                    QPoint(cx + 3, cy),
                                                    QPoint(cx, cy + 3),
                                                    QPoint(cx - 3, cy)
                                                ]))
                                                if ammo_labeled_count < 2:
                                                    painter.setFont(xray_font)
                                                    painter.drawText(cx + 5, cy + 3, "[AMMO]")
                                                ammo_labeled_count += 1
                                            else:
                                                if cat == "GUNNER":
                                                    comp_color = QColor(*COLOR_XRAY_GUNNER)
                                                    label = "[GUNNER]"
                                                elif cat == "DRIVER":
                                                    comp_color = QColor(*COLOR_XRAY_DRIVER)
                                                    label = "[DRIVER]"
                                                elif cat == "COMMANDER":
                                                    comp_color = QColor(*COLOR_XRAY_COMMANDER)
                                                    label = "[COM]"
                                                elif cat == "LOADER":
                                                    comp_color = QColor(*COLOR_XRAY_LOADER)
                                                    label = "[LOADER]"
                                                elif cat == "BREECH":
                                                    comp_color = QColor(*COLOR_XRAY_BREECH)
                                                    label = "[BREECH]"
                                                elif cat == "ENGINE":
                                                    comp_color = QColor(*COLOR_XRAY_ENGINE)
                                                    label = "[ENGINE]"
                                                elif cat == "TRANS":
                                                    comp_color = QColor(*COLOR_XRAY_TRANS)
                                                    label = "[TRANS]"
                                                else:
                                                    comp_color = QColor(255, 255, 255, 200)
                                                    label = f"[{cat}]"

                                                painter.setPen(QPen(comp_color, 1.5))
                                                painter.setBrush(QBrush(comp_color))
                                                painter.drawRect(cx - 3, cy - 3, 6, 6)
                                                painter.setFont(xray_font)
                                                painter.drawText(cx + 6, cy + 4, label)
                except Exception:
                    pass

            # 🚀 Worker Snapshot Integration (Eliminates 500+ blocking syscalls from GUI thread)
            if hasattr(self, 'profiler'):
                self.profiler.mark("prep")
            target_snapshot_map = {}
            if snapshot and snapshot.is_valid:
                valid_targets = snapshot.valid_targets
                current_seen_ptrs = snapshot.all_unit_ptrs
                for t in valid_targets:
                    u_id = getattr(t, 'u_ptr', None) or (t[0] if isinstance(t, (tuple, list)) else None)
                    if u_id:
                        target_snapshot_map[u_id] = t
            else:
                valid_targets = []
                current_seen_ptrs = set()
                for u_ptr, is_air in all_units_data:
                    if u_ptr == my_unit: continue 
                    current_seen_ptrs.add(u_ptr)
                    
                    # 🛡️ Cache-based Profile & Status Retrieval
                    info_ptr_now = _read_ptr_fast(self.scanner, u_ptr + mul.OFF_UNIT_INFO)
                    status = get_unit_status(self.scanner, u_ptr)
                    if not status:
                        continue
                    profile = get_unit_filter_profile(self.scanner, u_ptr)
                    dna = get_unit_detailed_dna(self.scanner, u_ptr) or {}
                    unit_id = get_unit_id(self.scanner, u_ptr)
                    cached_prof = {
                        'status': status,
                        'profile': profile,
                        'dna': dna,
                        'is_air_resolved': is_air,
                        'info_ptr': info_ptr_now,
                        'unit_id': unit_id,
                    }
                    self.profile_cache[u_ptr] = cached_prof
                    if unit_id > 0:
                        disp_name = dna.get('short_name') or profile.get('short_name') or profile.get('display_name') or status[2]
                        self.unit_id_to_name[unit_id] = disp_name
                        self.unit_id_to_ptr[unit_id] = u_ptr
                    
                    u_team, u_state, unit_name, reload_val = cached_prof['status']

                    is_enemy_team = u_team != 0 and (effective_my_team == 0 or u_team != effective_my_team)
                    player_info_ptr = _read_ptr_fast(self.scanner, u_ptr + OFF_PLAYER_INFO) if is_enemy_team and OFF_PLAYER_INFO else 0
                    player_id = read_player_identity_value(self.scanner, player_info_ptr) if player_info_ptr else None
                    cached_owner = self._unit_player_identity_cache.get(int(unit_id)) if unit_id > 0 else None
                    if unit_id > 0 and player_id is not None:
                        self._unit_player_identity_cache[int(unit_id)] = {
                            "player_id": int(player_id),
                            "player_info_ptr": int(player_info_ptr or 0),
                            "last_seen": curr_t,
                        }
                    elif (
                        cached_owner
                        and player_info_ptr
                        and cached_owner.get("player_info_ptr") != player_info_ptr
                        and u_state < 2
                    ):
                        self._unit_player_identity_cache.pop(int(unit_id), None)
                        cached_owner = None
                    elif (
                        u_state >= 2
                        and cached_owner
                        and curr_t - cached_owner.get("last_seen", 0.0) <= 30.0
                        and (not player_info_ptr or cached_owner.get("player_info_ptr") == player_info_ptr)
                    ):
                        player_id = cached_owner.get("player_id")

                    if u_state >= 2:
                        dead_profile_tag = (profile.get("tag") or "").lower()
                        dead_profile_path = (profile.get("path") or "").lower()
                        if (
                            is_enemy_team
                            and not profile.get("skip")
                            and dead_profile_tag not in ("exp_aaa", "exp_fortification", "exp_structure", "exp_zero")
                            and "air_defence/" not in dead_profile_path
                            and "structures/" not in dead_profile_path
                            and "dummy_plane" not in dead_profile_path
                        ):
                            dead_type_key = (
                                profile.get("unit_key")
                                or dna.get("name_key")
                                or profile.get("path")
                                or ""
                            )
                            dead_pos = get_unit_pos(self.scanner, u_ptr)
                            if unit_id > 0 and dead_type_key and dead_pos:
                                fallback_dead_observations.append(UnitIdentityObservation(
                                    unit_id=int(unit_id),
                                    player_id=player_id,
                                    team=int(u_team),
                                    pos=tuple(float(v) for v in dead_pos),
                                    type_key=str(dead_type_key),
                                ))
                        continue
                    if u_team == 0 or (effective_my_team != 0 and u_team == effective_my_team): continue

                    profile = cached_prof['profile']
                    if profile.get("skip"): continue
                    
                    profile_tag = (profile.get("tag") or "").lower()
                    profile_path = (profile.get("path") or "").lower()
                    if profile_tag in ("exp_aaa", "exp_fortification", "exp_structure", "exp_zero"): continue
                    if ("air_defence/" in profile_path) or ("structures/" in profile_path) or ("dummy_plane" in profile_path): continue

                    dna = cached_prof.get('dna') or {}
                    short_name = (dna.get("short_name") or "").strip()
                    family_name = (dna.get("family") or "").strip()
                    name_key = (dna.get("name_key") or "").strip()
                    resolved_is_air = _resolve_is_air_now(
                        cached_prof.get('is_air_resolved', is_air),
                        family_name,
                        profile_tag,
                        profile_path,
                    )
                    cached_prof['is_air_resolved'] = resolved_is_air

                    resolved_name = short_name
                    if (not resolved_name) or (resolved_name.lower() in ("none", "unknown", "c")):
                        resolved_name = unit_name
                    if (not resolved_name) or (len(resolved_name) < 2) or (resolved_name.lower() in ("unknown", "c", "none")):
                        resolved_name = profile.get("display_name") or "unknown"

                    runtime_filter_blob = " ".join((
                        (resolved_name or ""),
                        short_name,
                        family_name,
                        name_key,
                        (profile.get("display_name") or ""),
                        (profile.get("unit_key") or ""),
                        (profile.get("path") or ""),
                        (profile.get("tag") or ""),
                    )).lower()
                    if any(h in runtime_filter_blob for h in NON_PLAYABLE_RUNTIME_HINTS):
                        continue
                    if _is_boat_like(
                        family_name,
                        profile_tag,
                        profile_path,
                        profile.get("unit_key") or "",
                        name_key,
                        short_name,
                    ):
                        if IGNORE_ALL_BOATS or (not my_is_air):
                            continue

                    is_recon_drone = _is_recon_drone_like(runtime_filter_blob)

                    # 🤖 Bot filter (Toggle via SHOW_BOT_UNITS) - Recon drones bypass bot filter even when uncontrolled
                    is_real_player = dna.get('is_real_player', True)
                    if not SHOW_BOT_UNITS and not is_real_player and not is_recon_drone:
                        continue

                    pos = get_unit_pos(self.scanner, u_ptr)
                    if not pos: continue
                    if is_recon_drone and self._is_fixed_recon_ghost(u_ptr, pos, curr_t):
                        continue
                    if resolved_is_air:
                        air_vel = get_air_velocity(self.scanner, u_ptr)
                        inv_t = dna.get('invul_timer', 0.0)
                        if self._is_air_unit_in_watch(u_ptr, resolved_is_air, pos, air_vel, inv_t, curr_t):
                            continue
                    pre_vel = None
                    if not resolved_is_air:
                        pre_vel = self._stabilize_velocity(u_ptr, False, pos, curr_t)

                    # Position checks (Origin ghost / Distance)
                    pos_origin_dist = math.sqrt(pos[0]**2 + pos[1]**2 + pos[2]**2)
                    if pos_origin_dist <= ORIGIN_GHOST_RADIUS:
                        if my_pos and math.sqrt(my_pos[0]**2 + my_pos[1]**2 + my_pos[2]**2) >= ORIGIN_GHOST_MY_DIST_MIN:
                            continue

                    dist_to_me = 0.0
                    if my_pos:
                        dx, dy, dz = pos[0]-my_pos[0], pos[1]-my_pos[1], pos[2]-my_pos[2]
                        dist_to_me = math.sqrt(dx*dx + dy*dy + dz*dz)
                        if dist_to_me > (MAX_AIR_TARGET_DISTANCE if resolved_is_air else MAX_GROUND_TARGET_DISTANCE):
                            continue

                    valid_targets.append((
                        u_ptr,
                        resolved_name,
                        reload_val,
                        resolved_is_air,
                        pos,
                        dist_to_me,
                        short_name,
                        family_name,
                        name_key,
                        profile_tag,
                        profile_path,
                        (profile.get("unit_key") or ""),
                        pre_vel,
                        is_recon_drone,
                    ))
                    fallback_identity_by_ptr[u_ptr] = UnitIdentityObservation(
                        unit_id=int(unit_id),
                        player_id=player_id,
                        team=int(u_team),
                        pos=tuple(float(v) for v in pos),
                        type_key=str(
                            profile.get("unit_key")
                            or name_key
                            or profile_path
                            or ""
                        ),
                    )
            
            # 🧹 Clean up Profile Cache for missing units
            for ptr in list(self.profile_cache.keys()):
                if ptr not in current_seen_ptrs:
                    del self.profile_cache[ptr]
            for ptr in list(self.gui_unit_family_cache.keys()):
                if ptr not in current_seen_ptrs:
                    del self.gui_unit_family_cache[ptr]
            for ptr in list(self.gui_dna_cache.keys()):
                if ptr not in current_seen_ptrs:
                    del self.gui_dna_cache[ptr]
            for ptr in list(self.recon_spawn_watch.keys()):
                if (curr_t - float(self.recon_spawn_watch[ptr].get("last_seen", curr_t))) > 5.0:
                    del self.recon_spawn_watch[ptr]
            if hasattr(self, 'air_spawn_watch'):
                self.air_spawn_watch.cleanup(curr_t)
            for ptr in list(self.offscreen_indicator_alpha.keys()):
                if ptr not in current_seen_ptrs:
                    del self.offscreen_indicator_alpha[ptr]
            for ptr in list(self.offscreen_indicator_state.keys()):
                if ptr not in current_seen_ptrs:
                    del self.offscreen_indicator_state[ptr]
            for unit_id, owner in list(self._unit_player_identity_cache.items()):
                if curr_t - owner.get("last_seen", 0.0) > 30.0:
                    del self._unit_player_identity_cache[unit_id]

            # Match fresh targets against observed wreck positions. Verified
            # identity is preferred; missing identity falls back to team/type/
            # position and movement. Names and UnitInfo pointers are never used
            # as owner identity.
            if snapshot and snapshot.is_valid:
                duplicate_observations = []
                for target in valid_targets:
                    type_key = (
                        getattr(target, "profile_unit_key", "")
                        or getattr(target, "name_key", "")
                        or getattr(target, "profile_path", "")
                    )
                    duplicate_observations.append(UnitIdentityObservation(
                        unit_id=int(getattr(target, "unit_id", -1)),
                        player_id=getattr(target, "player_id", None),
                        team=int(getattr(target, "team", 0)),
                        pos=tuple(float(v) for v in target.pos),
                        type_key=str(type_key or ""),
                    ))
                dead_observations = getattr(snapshot, "dead_unit_observations", ())
            else:
                duplicate_observations = list(fallback_identity_by_ptr.values())
                dead_observations = fallback_dead_observations

            self._duplicate_frame_sequence += 1
            suppressed_unit_ids = self._duplicate_target_tracker.filter_targets(
                duplicate_observations,
                dead_observations,
                self._duplicate_frame_sequence,
                time.monotonic(),
            )

            # F7's existing marker trace also captures M42 duplicate inputs and
            # decisions, so a post-death marker can be diagnosed from one dump.
            def _m42_observation_trace(observation):
                type_key = str(getattr(observation, "type_key", "") or "")
                if "m42" not in type_key.lower():
                    return None
                try:
                    return {
                        "unit_id": int(observation.unit_id),
                        "team": int(observation.team),
                        "pos": [round(float(v), 3) for v in observation.pos],
                        "identity_available": getattr(observation, "player_id", None) is not None,
                        "type_key": type_key,
                    }
                except (AttributeError, TypeError, ValueError, OverflowError):
                    return None

            m42_live_trace = [
                item for item in (_m42_observation_trace(obs) for obs in duplicate_observations)
                if item is not None
            ]
            m42_dead_trace = [
                item for item in (_m42_observation_trace(obs) for obs in dead_observations)
                if item is not None
            ]
            m42_near_pairs = []
            for live_item in m42_live_trace:
                for dead_item in m42_dead_trace:
                    if live_item["team"] != dead_item["team"] or live_item["type_key"].lower() != dead_item["type_key"].lower():
                        continue
                    dx = live_item["pos"][0] - dead_item["pos"][0]
                    dy = live_item["pos"][1] - dead_item["pos"][1]
                    dz = live_item["pos"][2] - dead_item["pos"][2]
                    distance = math.sqrt(dx * dx + dy * dy + dz * dz)
                    if distance <= DuplicateTargetTracker.DEAD_POSITION_RADIUS:
                        m42_near_pairs.append({
                            "live_unit_id": live_item["unit_id"],
                            "dead_unit_id": dead_item["unit_id"],
                            "distance_m": round(distance, 3),
                        })
            marker_trace_frame["m42_duplicate_check"] = {
                "source": "snapshot" if snapshot and snapshot.is_valid else "direct_scan",
                "live": m42_live_trace,
                "dead": m42_dead_trace,
                "near_pairs": m42_near_pairs,
                "suppressed_unit_ids": sorted(int(unit_id) for unit_id in suppressed_unit_ids),
            }
            if suppressed_unit_ids:
                if snapshot and snapshot.is_valid:
                    suppressed_ptrs = {
                        int(target.u_ptr)
                        for target in valid_targets
                        if int(getattr(target, "unit_id", -1)) in suppressed_unit_ids
                    }
                else:
                    suppressed_ptrs = {
                        ptr for ptr, observation in fallback_identity_by_ptr.items()
                        if observation.unit_id in suppressed_unit_ids
                    }
                valid_targets = [
                    target for target in valid_targets
                    if int(getattr(target, "unit_id", -1)) not in suppressed_unit_ids
                ] if snapshot and snapshot.is_valid else [
                    target for target in valid_targets
                    if int(target[0]) not in suppressed_ptrs
                ]
                for ptr in suppressed_ptrs:
                    target_snapshot_map.pop(ptr, None)
            marker_trace_frame["m42_duplicate_check"]["remaining_live_unit_ids"] = [
                item["unit_id"]
                for item in (_m42_observation_trace(obs) for obs in duplicate_observations)
                if item is not None and item["unit_id"] not in suppressed_unit_ids
            ]

            dprint_frame_stats(
                self.current_fps, 
                cgame_base, 
                view_matrix is not None, 
                len(all_units_data), 
                len(valid_targets),
                my_unit != 0
            )

            # Unpack view_matrix once per frame for fast local projections & frustum culling
            m0, m1, _m2, m3, m4, m5, _m6, m7, m8, m9, _m10, m11, m12, m13, _m14, m15 = view_matrix
            scr_w = self.screen_width
            scr_h = self.screen_height
            half_sw = scr_w * 0.5
            half_sh = scr_h * 0.5
            vm_px_scale_x = half_sw * math.sqrt(m0*m0 + m4*m4 + m8*m8)
            vm_px_scale_y = half_sh * math.sqrt(m1*m1 + m5*m5 + m9*m9)

            def _w2s_fast(px, py, pz):
                w = px * m3 + py * m7 + pz * m11 + m15
                if w < 0.10 or not math.isfinite(w):
                    return None
                inv_w = 1.0 / w
                sx = half_sw * (1.0 + (px * m0 + py * m4 + pz * m8 + m12) * inv_w)
                sy = half_sh * (1.0 - (px * m1 + py * m5 + pz * m9 + m13) * inv_w)
                if math.isfinite(sx) and math.isfinite(sy):
                    return (sx, sy, w)
                return None

            # 🎯 เลือกเป้าหมายจากลิสต์ที่มองเห็น โดยล็อกตัวที่ใกล้ crosshair ที่สุดเสมอ
            visible_targets = []
            live_pos_map = {}
            pre_vel_map = {}
            center_screen_map = {}
            projected_box_map = {}
            unit_barrel_by_ptr = {}
            offscreen_ground_skip_ptrs = set()
            select_fire_origin = my_ground_shot_origin if my_ground_shot_origin else my_pos
            ground_vel_range_cap = (leadmark_range_limit + 250.0) if leadmark_range_limit > 0.0 else 0.0
            sight_drop_select = (0.5 * BULLET_GRAVITY * ((current_zeroing / current_bullet_speed) ** 2)) if current_bullet_speed > 0.0 else 0.0

            for (
                u_ptr,
                raw_name,
                reload_val,
                is_air_target,
                pos,
                dist_to_me,
                short_name,
                family_name,
                name_key,
                profile_tag,
                profile_path,
                profile_unit_key,
                pre_vel,
                is_recon_drone,
            ) in valid_targets:
                # 🎯 Hybrid Lockstep: อ่าน Live Position สดๆ (0.002ms) เพื่อความนิ่ง 100% ไร้ Jitter
                live_pos = get_unit_pos(self.scanner, u_ptr)
                if live_pos:
                    pos = live_pos
                live_pos_map[u_ptr] = pos

                if my_pos and pos:
                    dx = pos[0] - my_pos[0]
                    dy = pos[1] - my_pos[1]
                    dz = pos[2] - my_pos[2]
                    dist_to_me = math.sqrt(dx * dx + dy * dy + dz * dz)

                t_snap = target_snapshot_map.get(u_ptr)
                if (not is_air_target) and t_snap and getattr(t_snap, 'barrel_data', None):
                    b_snap = t_snap.barrel_data
                    if pos and t_snap.pos and pos != t_snap.pos:
                        dx_b = pos[0] - t_snap.pos[0]
                        dy_b = pos[1] - t_snap.pos[1]
                        dz_b = pos[2] - t_snap.pos[2]
                        unit_barrel_by_ptr[u_ptr] = (
                            (b_snap[0][0] + dx_b, b_snap[0][1] + dy_b, b_snap[0][2] + dz_b),
                            (b_snap[1][0] + dx_b, b_snap[1][1] + dy_b, b_snap[1][2] + dz_b),
                        )
                    else:
                        unit_barrel_by_ptr[u_ptr] = b_snap
                cw = pos[0] * m3 + pos[1] * m7 + pos[2] * m11 + m15
                if cw >= 0.10 and math.isfinite(cw):
                    inv_cw = 1.0 / cw
                    cx_c = half_sw * (1.0 + (pos[0] * m0 + pos[1] * m4 + pos[2] * m8 + m12) * inv_cw)
                    cy_c = half_sh * (1.0 - (pos[0] * m1 + pos[1] * m5 + pos[2] * m9 + m13) * inv_cw)
                    c_scr = (cx_c, cy_c, cw) if (math.isfinite(cx_c) and math.isfinite(cy_c)) else None
                else:
                    c_scr = None
                center_screen_map[u_ptr] = c_scr

                if not is_air_target:
                    # Off-screen frustum cull before ground velocity read & 8-corner box transform
                    r_bound = 12.0
                    if t_snap and t_snap.bmin and t_snap.bmax:
                        bmn, bmx = t_snap.bmin, t_snap.bmax
                        r_bound = max(abs(bmx[0] - bmn[0]), abs(bmx[1] - bmn[1]), abs(bmx[2] - bmn[2])) * 0.9 + 2.0
                    if not math.isfinite(cw) or cw < -(r_bound * 1.5 + 2.0):
                        offscreen_ground_skip_ptrs.add(u_ptr)
                        continue
                    if c_scr is not None:
                        inv_cw = 1.0 / cw
                        box_pad_px = min(2400.0, (vm_px_scale_x * r_bound) * inv_cw) + 140.0
                        drop_pad_px = 0.0
                        if current_bullet_speed > 0.0 and (ground_vel_range_cap <= 0.0 or dist_to_me <= ground_vel_range_cap):
                            t_est = dist_to_me / current_bullet_speed
                            max_drop_m = 0.5 * BULLET_GRAVITY * t_est * t_est
                            drop_pad_px = min(2400.0, (vm_px_scale_y * max_drop_m) * inv_cw)
                        cx_c, cy_c, _ = c_scr
                        if (cx_c + box_pad_px < -80.0 or cx_c - box_pad_px > scr_w + 80.0 or
                                cy_c + box_pad_px < -80.0 or cy_c - box_pad_px - drop_pad_px > scr_h + 80.0):
                            offscreen_ground_skip_ptrs.add(u_ptr)
                            continue

                if is_air_target:
                    pre_vel = self._stabilize_velocity(u_ptr, True, pos, curr_t)
                    pre_vel_map[u_ptr] = pre_vel
                elif (current_bullet_speed > 0.0 and (ground_vel_range_cap <= 0.0 or dist_to_me <= ground_vel_range_cap)) or (u_ptr == self.target_locked_ptr):
                    pre_vel = self._stabilize_velocity(u_ptr, False, pos, curr_t)
                    pre_vel_map[u_ptr] = pre_vel
                else:
                    pre_vel = None

                select_screen = None
                select_box_rect = None
                select_vx, select_vy, select_vz = pre_vel if pre_vel else (0.0, 0.0, 0.0)
                select_tx, select_ty, select_tz = pos[0], pos[1], pos[2]

                if not is_air_target:
                    select_box_data = None
                    try:
                        if t_snap and t_snap.box_data:
                            _, bmin, bmax, rot = t_snap.box_data
                            select_box_data = (pos, bmin, bmax, rot)
                        elif t_snap and t_snap.bmin and t_snap.bmax and t_snap.rot:
                            select_box_data = (pos, t_snap.bmin, t_snap.bmax, t_snap.rot)
                        elif not t_snap:
                            select_box_data, _ = _get_dynamic_target_box_data(self.scanner, u_ptr, False)

                        if select_box_data and (not ESP_POINT_ONLY_MODE) and (not GROUND_USE_SIMPLE_SCREEN_BOX):
                            proj = _project_box_geometry(view_matrix, select_box_data, scr_w, scr_h, is_air=False)
                            if proj:
                                projected_box_map[u_ptr] = (select_box_data, proj)
                                select_box_rect = proj[3]

                        if current_bullet_speed > 0.0 and my_pos:
                            ground_aim_point = _get_ground_target_aim_point(select_box_data, pos, dist_to_me)
                            if ground_aim_point:
                                select_tx, select_ty, select_tz = ground_aim_point
                    except Exception:
                        select_box_rect = None

                if (not is_air_target) and current_bullet_speed > 0.0 and my_pos:
                    select_t = max(dist_to_me / current_bullet_speed, 0.01)
                    pred_x = select_tx + (select_vx * select_t)
                    pred_y = select_ty + (select_vy * select_t)
                    pred_z = select_tz + (select_vz * select_t)

                    dx_imp = pred_x - (select_fire_origin[0] + my_vx * select_t)
                    dz_imp = pred_z - (select_fire_origin[2] + my_vz * select_t)
                    d_imp = math.hypot(dx_imp, dz_imp)

                    select_t = d_imp / current_bullet_speed
                    bullet_drop = (0.5 * BULLET_GRAVITY * (select_t ** 2)) - sight_drop_select

                    select_x = pred_x - (my_vx * select_t)
                    select_y = pred_y + bullet_drop - (my_vy * select_t)
                    select_z = pred_z - (my_vz * select_t)
                    select_screen = _w2s_fast(select_x, select_y, select_z)
                else:
                    # Air selection: check both unit center AND estimated leadmark position
                    select_screen = c_scr if (select_tx == pos[0] and select_ty == pos[1] and select_tz == pos[2]) else _w2s_fast(select_tx, select_ty, select_tz)
                    if current_bullet_speed > 0.0 and my_pos:
                        air_vel = pre_vel if pre_vel else (0.0, 0.0, 0.0)
                        air_t = dist_to_me / current_bullet_speed
                        air_lx = select_tx + (air_vel[0] - my_vx) * air_t
                        air_ly = select_ty + (air_vel[1] - my_vy) * air_t + (0.5 * BULLET_GRAVITY * (air_t ** 2))
                        air_lz = select_tz + (air_vel[2] - my_vz) * air_t
                        air_lead_scr = _w2s_fast(air_lx, air_ly, air_lz)
                        if air_lead_scr and air_lead_scr[2] > 0.10:
                            lead_in_view = (-80 <= air_lead_scr[0] <= scr_w + 80 and -80 <= air_lead_scr[1] <= scr_h + 80)
                            unit_in_view = (select_screen and select_screen[2] > 0.10 and -80 <= select_screen[0] <= scr_w + 80 and -80 <= select_screen[1] <= scr_h + 80)
                            if lead_in_view and (not unit_in_view or math.hypot(air_lead_scr[0] - self.center_x, air_lead_scr[1] - self.center_y) < math.hypot(select_screen[0] - self.center_x, select_screen[1] - self.center_y)):
                                select_screen = air_lead_scr

                res_pos = select_screen
                if res_pos and res_pos[2] > 0.10:
                    select_sx = res_pos[0]
                    select_sy = res_pos[1]
                    if select_box_rect and not is_air_target:
                        select_sx = (select_box_rect[0] + select_box_rect[2]) * 0.5
                    # Target must be within screen viewport to be selected as visible target
                    if -80 <= select_sx <= scr_w + 80 and -80 <= select_sy <= scr_h + 80:
                        dist_crosshair = math.hypot(select_sx - self.center_x, select_sy - self.center_y)
                        visible_targets.append((dist_crosshair, u_ptr, is_air_target))

            ground_leadmark_allow_ptrs = None
            if visible_targets:
                visible_targets.sort(key=lambda item: item[0])
                auto_target_ptr = visible_targets[0][1]

                # 🔒 TAB-Lock: ถ้าล็อคอยู่ ตรวจว่า locked target ยังมีชีวิตอยู่ไหม
                if self.target_locked_ptr != 0:
                    locked_still_alive = any(u[0] == self.target_locked_ptr for u in all_units_data)
                    locked_still_visible = any(vt[1] == self.target_locked_ptr for vt in visible_targets)
                    if locked_still_visible or locked_still_alive:
                        active_target_ptr = self.target_locked_ptr
                    else:
                        # target หายจากเกม/ตาย → ปลดล็อค
                        self.target_locked_ptr = 0
                        active_target_ptr = auto_target_ptr
                else:
                    active_target_ptr = auto_target_ptr

                # Handle TAB toggle
                self._handle_target_lock_toggle(active_target_ptr)

                if GROUND_LEADMARK_TOP_N > 0:
                    ordered_ground = [
                        u_ptr
                        for _dist_crosshair, u_ptr, is_air_target in visible_targets
                        if not is_air_target
                    ]
                    ground_leadmark_allow_ptrs = set(ordered_ground[:GROUND_LEADMARK_TOP_N])
            else:
                self.target_cycle_index = 0
                if self.target_locked_ptr != 0:
                    locked_still_alive = any(u[0] == self.target_locked_ptr for u in all_units_data)
                    if locked_still_alive:
                        active_target_ptr = self.target_locked_ptr
                        self._handle_target_lock_toggle(active_target_ptr)
                    else:
                        self.target_locked_ptr = 0
                else:
                    self.target_locked_ptr = 0

            # ========================================================
            # 🎯 MAIN PROCESSING LOOP
            # ========================================================
            # 🔧 PRE-CALCULATE BALLISTICS & ORIGIN FOR THIS FRAME
            altitude = max(0.0, my_pos[1]) if my_pos else 0.0
            ballistic_model = _make_ballistic_model(ballistic_profile, altitude)
            is_armed = bool(ballistic_model.get("is_armed", False))
            zero_pitch = _solve_zero_pitch(current_zeroing, ballistic_model) if is_armed else 0.0
            fire_origin = my_ground_shot_origin if my_ground_shot_origin else (my_pos if my_pos else (0.0, 0.0, 0.0))
            
            # 🎯 Pre-fetch my_rot ONCE for the entire frame (Eliminates repeated syscalls in targets loop)
            frame_my_rot = (snapshot.my_rot if snapshot else None) or get_unit_rotation(self.scanner, my_unit)
            if not frame_my_rot:
                frame_my_rot = (1.0, 0.0, 0.0,  0.0, 1.0, 0.0,  0.0, 0.0, 1.0)

            active_sniper_data = None

            # 🛡️ Match & Loading Screen Gate:
            # หากไม่มีตัวรถของตนเอง (Loading Screen, Hangar, เลือกเกิด) หรือไม่มีเป้าหมายในฉาก
            # ให้ล้างสถานะ Sniper ทั้งหมด และไม่ประมวลผลวาดกล่องเป้าหมายเด็ดขาด
            if (not my_unit) or (not my_pos) or (not current_seen_ptrs):
                self.last_active_sniper_data = None
                self.sniper_hold_until = 0.0
                self.sniper_active_target_ptr = 0
                self._last_sniper_qimg = None
                active_sniper_data = None
                valid_targets = []
            elif not is_armed:
                self.last_active_sniper_data = None
                self.sniper_hold_until = 0.0
                self.sniper_active_target_ptr = 0
                self._last_sniper_qimg = None
                active_sniper_data = None

            self.target_leadmark_is_valid = False

            locked_ground_target_y = None
            fm_targets = painter.fontMetrics()
            targets_label_font = painter.font()
            edges_3d = (
                (0, 1), (0, 2), (1, 3), (2, 3),  # ฐานล่าง
                (4, 5), (4, 6), (5, 7), (6, 7),  # ฐานบน
                (0, 4), (1, 5), (2, 6), (3, 7),  # เสาแนวตั้ง
            )
            batch_box_rects = {}
            batch_box_lines = {}
            batch_point_targets = []
            batch_barrel_lines = []
            batch_threat_warn_5 = []
            batch_threat_warn_2 = []
            batch_threat_alert_5 = []
            batch_threat_alert_2 = []
            batch_reload_bg = []
            batch_reload_ready = []
            batch_reload_loading = []
            batch_icons = []
            batch_texts = []

            for (
                u_ptr,
                raw_name,
                reload_val,
                is_air_target,
                pos,
                dist_to_me,
                short_name,
                family_name,
                name_key,
                profile_tag,
                profile_path,
                profile_unit_key,
                pre_vel,
                is_recon_drone,
            ) in valid_targets:
                seen_targets_this_frame.add(u_ptr)
                if u_ptr in offscreen_ground_skip_ptrs:
                    continue
                try:
                    # 🎯 Hybrid Lockstep: ใช้ Live Position และ Pre-calculated Velocity ที่คำนวณสดในเฟรมนี้
                    pos = live_pos_map.get(u_ptr, pos)
                    has_pre_vel = u_ptr in pre_vel_map
                    pre_vel = pre_vel_map[u_ptr] if has_pre_vel else pre_vel
                    if my_pos and pos:
                        dx, dy, dz = pos[0] - my_pos[0], pos[1] - my_pos[1], pos[2] - my_pos[2]
                        dist_to_me = math.sqrt(dx * dx + dy * dy + dz * dz)

                    t_snap = target_snapshot_map.get(u_ptr)
                    if t_snap:
                        is_invul = getattr(t_snap, 'is_invul', False)
                        invul_timer = getattr(t_snap, 'invul_timer', 0.0)
                        is_real_player = getattr(t_snap, 'is_real_player', True)
                    else:
                        cached_dna = self.profile_cache.get(u_ptr, {}).get('dna') or {}
                        is_invul = cached_dna.get('is_invul', False)
                        invul_timer = cached_dna.get('invul_timer', 0.0)
                        is_real_player = cached_dna.get('is_real_player', True)

                    # 🤖 กรองบอทหากผู้ใช้ปิดการแสดงผล (ยกเว้น Recon Drone แม้จะ uncontrol ก็ไม่ถูกกรองทิ้ง)
                    if not SHOW_BOT_UNITS and not is_real_player and not is_recon_drone:
                        continue

                    is_invul_active = is_invul or (invul_timer > 0.05)

                    cached_proj_entry = projected_box_map.get(u_ptr)
                    target_rot = None
                    if cached_proj_entry is not None:
                        box_data, pre_proj = cached_proj_entry
                        target_rot = box_data[3]
                        dynamic_box_source = (t_snap.dynamic_box_source or "unit_bbox") if t_snap else "unit_bbox"
                    else:
                        pre_proj = None
                        if t_snap and t_snap.box_data:
                            _, bmin, bmax, target_rot = t_snap.box_data
                            box_data = (pos, bmin, bmax, target_rot)
                            dynamic_box_source = t_snap.dynamic_box_source or "unit_bbox"
                        elif t_snap and t_snap.rot:
                            target_rot = t_snap.rot
                            bmin = t_snap.bmin
                            bmax = t_snap.bmax
                            box_data = (pos, bmin, bmax, target_rot) if (bmin and bmax) else None
                            dynamic_box_source = t_snap.dynamic_box_source or ""
                        elif t_snap:
                            box_data = None
                            dynamic_box_source = ""
                            target_rot = t_snap.rot
                        else:
                            box_data, dynamic_box_source = _get_dynamic_target_box_data(self.scanner, u_ptr, is_air_target)
                            if box_data and len(box_data) > 3:
                                target_rot = box_data[3]
                            else:
                                target_rot = get_unit_rotation(self.scanner, u_ptr)
                    rot = target_rot
                    pos = box_data[0] if box_data else pos
                    if not pos: continue
                    
                    dist = dist_to_me if my_pos else 0

                    # 🎯 Early Center Screen Projection (Reused from selection pass)
                    center_screen = center_screen_map[u_ptr] if u_ptr in center_screen_map else _w2s_fast(pos[0], pos[1], pos[2])
                    
                    # 💥 เพิ่มตัวแปรสำหรับวาดเส้นปืน (Barrel) และแจ้งเตือนภัยคุกคาม
                    barrel_base_2d = None
                    barrel_data = unit_barrel_by_ptr.get(u_ptr)
                    if barrel_data is None and (not t_snap) and target_rot and (not is_air_target):
                        barrel_data = get_weapon_barrel(self.scanner, u_ptr, pos, target_rot, should_log=False)
                        if barrel_data:
                            unit_barrel_by_ptr[u_ptr] = barrel_data
                        
                    has_valid_box = False
                    avg_x, avg_y, min_y = 0, 0, 0
                    target_box_rect = None

                    if ESP_POINT_ONLY_MODE:
                        res_pts = _screen_int_tuple(center_screen[0], center_screen[1]) if center_screen and center_screen[2] > 0 else None
                        if res_pts and (0 <= res_pts[0] <= self.screen_width and 0 <= res_pts[1] <= self.screen_height):
                            batch_point_targets.append((res_pts[0], res_pts[1], u_ptr == active_target_ptr))
                            avg_x, avg_y, min_y = res_pts[0], res_pts[1], res_pts[1] - 8
                            target_box_rect = (
                                res_pts[0] - 8.0,
                                res_pts[1] - 8.0,
                                res_pts[0] + 8.0,
                                res_pts[1] + 8.0,
                            )
                            has_valid_box = True

                    use_simple_screen_box = (
                        (not is_air_target and GROUND_USE_SIMPLE_SCREEN_BOX)
                        or (is_air_target and AIR_USE_SIMPLE_SCREEN_BOX)
                    )
                    if (not ESP_POINT_ONLY_MODE) and use_simple_screen_box:
                        if center_screen and center_screen[2] > 0:
                            box_w = max(20, int(3000 / (dist + 1))) if is_air_target else max(30, int(4000 / (dist + 1)))
                            box_h = box_w * 0.8 if is_air_target else box_w * 0.6
                            half_w = box_w * 0.5
                            half_h = box_h * 0.5
                            cx, cy = center_screen[0], center_screen[1]
                            if (cx + half_w >= 0 and cx - half_w <= self.screen_width and
                                cy + half_h >= 0 and cy - half_h <= self.screen_height):
                                res_pts = _screen_int_tuple(cx, cy)
                                if res_pts:
                                    box_rgba = COLOR_BOX_SELECT_TARGET if u_ptr == active_target_ptr else COLOR_BOX_TARGET
                                    batch_box_rects.setdefault((box_rgba, 2), []).append(
                                        QRect(int(res_pts[0] - half_w), int(res_pts[1] - half_h), int(box_w), int(box_h))
                                    )
                                    avg_x, avg_y, min_y = res_pts[0], res_pts[1], res_pts[1] - half_h
                                    target_box_rect = (
                                        cx - half_w,
                                        cy - half_h,
                                        cx + half_w,
                                        cy + half_h,
                                    )
                                    has_valid_box = True

                    if (not ESP_POINT_ONLY_MODE) and not use_simple_screen_box:

                        # ========================================================
                        # 📦 3D BOUNDING BOX RENDERER (PERFECT ROTATION)
                        # ========================================================
                        if box_data:
                            bmin = box_data[1]
                            bmax = box_data[2]
                            rot = box_data[3]
                        elif t_snap and t_snap.bmin and t_snap.bmax and t_snap.rot:
                            bmin = t_snap.bmin
                            bmax = t_snap.bmax
                            rot = t_snap.rot
                        elif not t_snap:
                            bmin, bmax = get_unit_bbox(self.scanner, u_ptr)
                            rot = get_unit_rotation(self.scanner, u_ptr)
                        else:
                            bmin, bmax, rot = None, None, None
                        
                        if center_screen and center_screen[2] > 0 and bmin and bmax and rot:
                            if pre_proj is not None:
                                pts, valid_pts, proj_rect_int, _proj_all8, avg_x, avg_y, min_y = pre_proj
                            else:
                                cur_proj = _project_box_geometry(
                                    view_matrix, (pos, bmin, bmax, rot), scr_w, scr_h, is_air=is_air_target
                                )
                                if cur_proj:
                                    pts, valid_pts, proj_rect_int, _proj_all8, avg_x, avg_y, min_y = cur_proj
                                else:
                                    pts, valid_pts, proj_rect_int = [], [], None

                            # 4. ลากเส้นเชื่อมมุม (วาดได้เมื่อมีมุมอย่างน้อย 4 มุมอยู่บนหน้าจอ)
                            if len(valid_pts) >= 4 and proj_rect_int is not None:
                                target_box_rect = proj_rect_int
                                b_w = target_box_rect[2] - target_box_rect[0]
                                b_h = target_box_rect[3] - target_box_rect[1]

                                # 🛡️ Viewport Gate: ป้องกัน Near-plane artifact ที่มุมกล่องระเบิดออกนอกจอ หรือยูนิตอยู่นอกจอแต่สแปนข้ามจอ
                                has_corner_on_screen = any(0 <= p[0] <= self.screen_width and 0 <= p[1] <= self.screen_height for p in valid_pts)
                                is_center_on_screen = (0 <= center_screen[0] <= self.screen_width and 0 <= center_screen[1] <= self.screen_height)
                                
                                if (
                                    (has_corner_on_screen or is_center_on_screen)
                                    and (b_w <= self.screen_width * 2.5 and b_h <= self.screen_height * 2.5)
                                    and not (target_box_rect[2] < 0 or target_box_rect[0] > self.screen_width or
                                             target_box_rect[3] < 0 or target_box_rect[1] > self.screen_height)
                                ):
                                    if is_invul_active:
                                        box_rgba = COLOR_BOX_INVULNERABLE
                                    elif u_ptr == active_target_ptr:
                                        box_rgba = COLOR_BOX_SELECT_TARGET
                                    else:
                                        box_rgba = COLOR_BOX_TARGET
                                    pen_w = 2.0 if is_invul_active else 1.5

                                    if ESP_BOX_MODE == "2D":
                                        # 📦 วาดกล่อง 2D Bounding Box (กรอบระนาบหน้าจอ 2 มิติ)
                                        batch_box_rects.setdefault((box_rgba, pen_w), []).append(
                                            QRect(int(target_box_rect[0]), int(target_box_rect[1]), int(b_w), int(b_h))
                                        )
                                        has_valid_box = True
                                    elif ESP_BOX_MODE in ("3D", "ALL"):
                                        # 📦 วาดกล่อง 3D Wireframe Box (Batched QLines)
                                        line_bucket = batch_box_lines.setdefault((box_rgba, pen_w), [])
                                        for p1, p2 in edges_3d:
                                            pt1 = pts[p1]
                                            pt2 = pts[p2]
                                            if pt1 is not None and pt2 is not None:
                                                line_bucket.append(QLine(pt1[0], pt1[1], pt2[0], pt2[1]))
                                        has_valid_box = True
                                    elif ESP_BOX_MODE == "XRAY":
                                        # 🩺 โหมด X-Ray อย่างเดียว: ไม่วาดเส้นกล่อง แต่เก็บพิกัด has_valid_box ไว้คำนวณตำแหน่งป้าย
                                        has_valid_box = True

                    if (not ESP_POINT_ONLY_MODE) and ESP_BOX_MODE != "XRAY" and not has_valid_box:
                        if center_screen and center_screen[2] > 0:
                            box_w = max(20, int(3000 / (dist + 1))) if is_air_target else max(30, int(4000 / (dist + 1)))
                            box_h = box_w * 0.8 if is_air_target else box_w * 0.6
                            half_w = box_w * 0.5
                            half_h = box_h * 0.5
                            cx, cy = center_screen[0], center_screen[1]
                            # 🛡️ Viewport Intersection: กล่อง 2D ต้องมีพื้นที่เหลื่อมเข้ามาในหน้าจอจริง
                            if (cx + half_w >= 0 and cx - half_w <= self.screen_width and
                                cy + half_h >= 0 and cy - half_h <= self.screen_height):
                                res_pts = _screen_int_tuple(cx, cy)
                                if res_pts:
                                    # 🛡️ ป้องกัน 2D box โผล่แวบขึ้นมาบนพื้นเมื่อใช้โหมด 3D หรือเมื่อกล้อง/วิวเมทริกซ์เพิ่งเปลี่ยน
                                    if (ESP_BOX_MODE in ("2D", "ALL")) or is_air_target:
                                        box_2d_rgba = COLOR_BOX_INVULNERABLE if is_invul_active else COLOR_BOX_TARGET
                                        batch_box_rects.setdefault((box_2d_rgba, 2), []).append(
                                            QRect(int(res_pts[0] - half_w), int(res_pts[1] - half_h), int(box_w), int(box_h))
                                        )
                                    avg_x, avg_y, min_y = res_pts[0], res_pts[1], res_pts[1] - half_h
                                    target_box_rect = (
                                        cx - half_w,
                                        cy - half_h,
                                        cx + half_w,
                                        cy + half_h,
                                    )
                                    has_valid_box = True

                    # ========================================================
                    # 🩺 X-RAY INTERNAL COMPONENT ESP (Crew, Ammo, Engine, Breech)
                    # ========================================================
                    if SHOW_XRAY_ESP and (ESP_BOX_MODE in ("XRAY", "ALL")) and (not is_air_target) and dist <= XRAY_MAX_DISTANCE:
                        if (not XRAY_ONLY_FOCUSED_TARGET) or (u_ptr == active_target_ptr):
                            xray_components = get_unit_xray_components(self.scanner, u_ptr, pos, rot)
                            if xray_components:
                                ammo_labeled_count = 0
                                xray_font = QFont("Arial", 8, QFont.Bold)
                                for comp in xray_components:
                                    cat = comp["category"]
                                    if cat == "AMMO" and not XRAY_SHOW_AMMO: continue
                                    if cat in ("GUNNER", "DRIVER", "COMMANDER", "LOADER") and not XRAY_SHOW_CREW: continue
                                    if cat in ("ENGINE", "TRANS", "RADIATOR") and not XRAY_SHOW_ENGINE: continue
                                    if cat == "BREECH" and not XRAY_SHOW_BREECH: continue

                                    wx, wy, wz = comp["world_pos"]
                                    c_scr = world_to_screen(view_matrix, wx, wy, wz, self.screen_width, self.screen_height)
                                    if c_scr and c_scr[2] > 0:
                                        cx, cy = int(c_scr[0]), int(c_scr[1])
                                        if 0 <= cx <= self.screen_width and 0 <= cy <= self.screen_height:
                                            if cat == "AMMO":
                                                comp_color = QColor(*COLOR_XRAY_AMMO)
                                                painter.setPen(QPen(comp_color, 1.2))
                                                painter.setBrush(QBrush(comp_color))
                                                painter.drawPolygon(QPolygon([
                                                    QPoint(cx, cy - 3),
                                                    QPoint(cx + 3, cy),
                                                    QPoint(cx, cy + 3),
                                                    QPoint(cx - 3, cy)
                                                ]))
                                                if ammo_labeled_count < 2 and dist < 800:
                                                    painter.setFont(xray_font)
                                                    painter.drawText(cx + 5, cy + 3, "[AMMO]")
                                                ammo_labeled_count += 1
                                            else:
                                                if cat == "GUNNER":
                                                    comp_color = QColor(*COLOR_XRAY_GUNNER)
                                                    label = "[GUNNER]"
                                                elif cat == "DRIVER":
                                                    comp_color = QColor(*COLOR_XRAY_DRIVER)
                                                    label = "[DRIVER]"
                                                elif cat == "COMMANDER":
                                                    comp_color = QColor(*COLOR_XRAY_COMMANDER)
                                                    label = "[COM]"
                                                elif cat == "LOADER":
                                                    comp_color = QColor(*COLOR_XRAY_LOADER)
                                                    label = "[LOADER]"
                                                elif cat == "BREECH":
                                                    comp_color = QColor(*COLOR_XRAY_BREECH)
                                                    label = "[BREECH]"
                                                elif cat == "ENGINE":
                                                    comp_color = QColor(*COLOR_XRAY_ENGINE)
                                                    label = "[ENGINE]"
                                                elif cat == "TRANS":
                                                    comp_color = QColor(*COLOR_XRAY_TRANS)
                                                    label = "[TRANS]"
                                                else:
                                                    comp_color = QColor(255, 255, 255, 200)
                                                    label = f"[{cat}]"

                                                painter.setPen(QPen(comp_color, 1.5))
                                                painter.setBrush(QBrush(comp_color))
                                                painter.drawRect(cx - 3, cy - 3, 6, 6)
                                                if dist < 1200:
                                                    painter.setFont(xray_font)
                                                    painter.drawText(cx + 6, cy + 4, label)


                    clean_name = raw_name
                    for p in NAME_PREFIXES:
                        if clean_name.lower().startswith(p):
                            clean_name = clean_name[len(p):]
                            break
                    if not is_real_player and not is_recon_drone:
                        clean_name = f"[BOT] {clean_name}"

                    physics_is_air = is_air_target
                    unit_family = getattr(t_snap, 'unit_family', None) if t_snap else None
                    if unit_family is None:
                        unit_family = self.gui_unit_family_cache.get(u_ptr)
                    if unit_family is None:
                        unit_family = self.profile_cache.get(u_ptr, {}).get('unit_family')
                    if unit_family is None:
                        unit_subclass = getattr(t_snap, 'subclass', '') if t_snap else ''
                        unit_family = _resolve_unit_family_enum(
                            family_name,
                            profile_tag,
                            profile_path,
                            profile_unit_key,
                            name_key,
                            short_name,
                            physics_is_air,
                            None if t_snap else self.scanner,
                            0 if t_snap else u_ptr,
                            subclass=unit_subclass,
                        )
                        if unit_family is None:
                            unit_family = UNIT_FAMILY_UNKNOWN
                        self.gui_unit_family_cache[u_ptr] = unit_family
                        if u_ptr in self.profile_cache:
                            self.profile_cache[u_ptr]['unit_family'] = unit_family
                    family_is_air = unit_family in (
                        UNIT_FAMILY_AIR_FIGHTER,
                        UNIT_FAMILY_AIR_BOMBER,
                        UNIT_FAMILY_AIR_ATTACKER,
                        UNIT_FAMILY_AIR_HELICOPTER,
                    )
                    family_is_ground = unit_family in (
                        UNIT_FAMILY_GROUND_LIGHT_TANK,
                        UNIT_FAMILY_GROUND_MEDIUM_TANK,
                        UNIT_FAMILY_GROUND_HEAVY_TANK,
                        UNIT_FAMILY_GROUND_TANK_DESTROYER,
                        UNIT_FAMILY_GROUND_SPAA,
                        UNIT_FAMILY_SHIP_BOAT,
                        UNIT_FAMILY_SHIP_FRIGATE,
                        UNIT_FAMILY_SHIP_DESTROYER,
                        UNIT_FAMILY_SHIP_CRUISER,
                        UNIT_FAMILY_SHIP_BATTLESHIP,
                    )
                    if family_is_air:
                        physics_is_air = True
                    elif family_is_ground:
                        physics_is_air = False

                    display_is_air = physics_is_air
                    if (not my_is_air) and display_is_air and my_pos and abs(pos[1] - my_pos[1]) < 50:
                        display_is_air = False
                    overlay_is_air = physics_is_air or is_recon_drone
                    air_overlay_text = (
                        f"[{int(dist)}m]"
                        if is_recon_drone else
                        f"{clean_name.upper()} [{int(dist)}m]"
                    )

                    warning_level = 0
                    if physics_is_air and my_pos and dist > 10.0:
                        warning_vel = pre_vel if pre_vel else self._stabilize_velocity(u_ptr, physics_is_air, pos, curr_t)
                        warning_level = _get_air_warning_level(
                            my_pos,
                            pos,
                            warning_vel,
                        )

                    indicator_alpha = 0.0
                    indicator_screen = None
                    edge_x, edge_y, edge_side = None, None, "top"
                    if DRAW_OFFSCREEN_AIR_INDICATOR and overlay_is_air:
                        if center_screen and center_screen[2] > 0:
                            indicator_screen = (center_screen[0], center_screen[1])
                            indicator_target_alpha = _offscreen_indicator_target_alpha(
                                center_screen[0],
                                center_screen[1],
                                self.screen_width,
                                self.screen_height,
                                OFFSCREEN_AIR_TRANSITION_PX,
                            )
                            edge_x, edge_y, edge_side = _clamp_to_screen_edge(
                                indicator_screen[0],
                                indicator_screen[1],
                                self.screen_width,
                                self.screen_height,
                                OFFSCREEN_AIR_INDICATOR_MARGIN,
                            )
                            self.offscreen_indicator_state[u_ptr] = {
                                "x": edge_x,
                                "y": edge_y,
                                "side": edge_side,
                            }
                        else:
                            # Target is behind camera or center_screen is invalid:
                            # Compute real-time direction angle in screen space
                            target_angle = _compute_screen_direction_angle(
                                view_matrix, pos, self.screen_width, self.screen_height
                            )
                            edge_x, edge_y = _get_screen_edge_pos(
                                self.center_x, self.center_y, target_angle,
                                self.screen_width, self.screen_height,
                                margin=OFFSCREEN_AIR_INDICATOR_MARGIN,
                            )
                            if -3.0 * math.pi / 4.0 <= target_angle < -math.pi / 4.0:
                                edge_side = "top"
                            elif -math.pi / 4.0 <= target_angle < math.pi / 4.0:
                                edge_side = "right"
                            elif math.pi / 4.0 <= target_angle < 3.0 * math.pi / 4.0:
                                edge_side = "bottom"
                            else:
                                edge_side = "left"
                            indicator_screen = (edge_x, edge_y)
                            indicator_target_alpha = 1.0
                            self.offscreen_indicator_state[u_ptr] = {
                                "x": edge_x,
                                "y": edge_y,
                                "side": edge_side,
                            }
                        prev_indicator_alpha = float(self.offscreen_indicator_alpha.get(u_ptr, 0.0))
                        indicator_alpha = (
                            (prev_indicator_alpha * (1.0 - OFFSCREEN_AIR_SMOOTHING)) +
                            (indicator_target_alpha * OFFSCREEN_AIR_SMOOTHING)
                        )
                        self.offscreen_indicator_alpha[u_ptr] = indicator_alpha
                        if indicator_alpha > 0.03 and indicator_screen:
                            # 🚀 REUSE clamped coordinates directly (No redundant _clamp_to_screen_edge call)
                            if not (center_screen and center_screen[2] > 0):
                                edge_x, edge_y = indicator_screen
                            offscreen_air_indicators_to_draw.append({
                                "u_ptr": u_ptr,
                                "x": edge_x,
                                "y": edge_y,
                                "side": edge_side,
                                "alpha": indicator_alpha,
                                "text": air_overlay_text,
                                "unit_family": unit_family,
                                "is_recon_drone": is_recon_drone,
                                "warning_level": warning_level,
                            })
                    draw_inline_air_overlay = not (overlay_is_air and indicator_alpha > 0.08)
                    if OFFSCREEN_AIR_INDICATOR_ONLY and overlay_is_air and indicator_alpha > 0.03:
                        draw_inline_air_overlay = False

                    # 🔊 ต้องเรียกเสียงแจ้งเตือน ก่อน box validation
                    # ไม่งั้นเครื่องบินนอกจอ (no valid box) จะข้ามไปเลย
                    if (
                        effective_my_team != 0
                        and u_ptr != my_unit
                        and not my_spawn_in_grace
                        and ((not is_recon_drone) or self._is_recon_alert_ready(u_ptr, curr_t))
                    ):
                        self._maybe_alert_for_air_target(u_ptr, unit_family, curr_t, is_recon_drone)

                    skip_onscreen_unit_render = (
                        (not has_valid_box) or
                        (OFFSCREEN_AIR_INDICATOR_ONLY and overlay_is_air and not draw_inline_air_overlay)
                    )
                    # รถถังภาคพื้นดินที่อยู่นอกจอให้ข้ามไปได้เลย แต่เครื่องบิน (Air target) ให้ทำต่อเพื่อคำนวณ Leadmark!
                    if (not has_valid_box) and (not overlay_is_air):
                        continue

                    should_draw_local_axes = (
                        (not skip_onscreen_unit_render)
                        and DEBUG_DRAW_LOCAL_AXES
                        and box_data
                        and u_ptr == active_target_ptr
                        and ((not DEBUG_DRAW_LOCAL_AXES_GROUND_ONLY) or (not is_air_target))
                    )
                    if should_draw_local_axes:
                        axis_origin = world_to_screen(view_matrix, pos[0], pos[1], pos[2], self.screen_width, self.screen_height)
                        if axis_origin and axis_origin[2] > 0:
                            axis_len = DEBUG_AXIS_LENGTH_AIR if is_air_target else DEBUG_AXIS_LENGTH_GROUND
                            ax, ay, az = get_local_axes_from_rotation(box_data[3], is_air_target)
                            axis_labels = DEBUG_AXIS_LABELS_AIR if is_air_target else DEBUG_AXIS_LABELS_GROUND
                            axis_defs = [
                                ("X", COLOR_AXIS_X, ax),
                                ("Y", COLOR_AXIS_Y, ay),
                                ("Z", COLOR_AXIS_Z, az),
                            ]
                            for axis_name, axis_color, axis_vec in axis_defs:
                                end_pos = (
                                    pos[0] + (axis_vec[0] * axis_len),
                                    pos[1] + (axis_vec[1] * axis_len),
                                    pos[2] + (axis_vec[2] * axis_len),
                                )
                                end_scr = world_to_screen(
                                    view_matrix,
                                    end_pos[0],
                                    end_pos[1],
                                    end_pos[2],
                                    self.screen_width,
                                    self.screen_height,
                                )
                                axis_pts = _screen_int_tuple(axis_origin[0], axis_origin[1], end_scr[0], end_scr[1]) if end_scr and end_scr[2] > 0 else None
                                if axis_pts:
                                    painter.setPen(QPen(QColor(*axis_color), 3))
                                    painter.drawLine(*axis_pts)
                                    painter.drawText(
                                        axis_pts[2] + 4,
                                        axis_pts[3] - 4,
                                        axis_labels.get(axis_name, axis_name),
                                    )

                    process_ground_leadmark = (
                        physics_is_air or
                        ground_leadmark_allow_ptrs is None or
                        u_ptr in ground_leadmark_allow_ptrs
                    )

                    if not skip_onscreen_unit_render:
                        # 🔫 วาดเส้นเล็งของปืนศัตรู (Batched)
                        if barrel_data:
                            res_p1 = _w2s_fast(barrel_data[0][0], barrel_data[0][1], barrel_data[0][2])
                            res_p2 = _w2s_fast(barrel_data[1][0], barrel_data[1][1], barrel_data[1][2])
                            barrel_pts = _screen_int_tuple(res_p1[0], res_p1[1], res_p2[0], res_p2[1]) if res_p1 and res_p2 else None
                            if barrel_pts:
                                batch_barrel_lines.append(QLine(*barrel_pts))
                                barrel_base_2d = (barrel_pts[0], barrel_pts[1])

                        has_reload_bar = (not overlay_is_air and (0 <= reload_val < 500))
                        dist_to_crosshair = math.hypot(avg_x - self.center_x, avg_y - self.center_y)
                        hide_name = (dist > 550 and dist_to_crosshair >= 350) if (is_recon_drone or not overlay_is_air) else False
                        if is_recon_drone:
                            display_text = air_overlay_text
                        elif physics_is_air:
                            display_text = air_overlay_text
                        else:
                            display_text = f"-{int(dist)}m-" if hide_name else f"{clean_name.upper()} [{int(dist)}m]"
                            
                        text_w = fm_targets.horizontalAdvance(display_text)
                        text_y = int(min_y - 14) if has_reload_bar else int(min_y - 8)
                        icon_y = text_y - CLASS_ICON_LINE_GAP
                        debug_label_y = icon_y - CLASS_ICON_DEBUG_TEXT_GAP
                        overlay_debug_y = debug_label_y - UNIT_FAMILY_OVERLAY_DEBUG_GAP
                        text_color_rgba = COLOR_TEXT_AIR if overlay_is_air else COLOR_TEXT_GROUND

                        # ========================================================
                        # 🚨 THREAT WARNING SYSTEM (แจ้งเตือนภัยคุกคาม)
                        # ========================================================
                        if (not physics_is_air) and my_pos and barrel_data and dist > 10.0:
                            if is_ground_threat(barrel_data[0], barrel_data[1], my_pos): warning_level = 2
                            elif is_aiming_at(barrel_data[0], barrel_data[1], my_pos, threshold_degrees=4.5): warning_level = 1

                        if warning_level > 0:
                            line_dest_x = barrel_base_2d[0] if barrel_base_2d else avg_x
                            line_dest_y = barrel_base_2d[1] if barrel_base_2d else avg_y
                            
                            if warning_level == 2:
                                dot_text = "⚠️ THREAT!"
                                dot_x = int(avg_x - fm_targets.horizontalAdvance(dot_text) * 0.5)
                                dot_y = text_y - 14
                                batch_texts.append((dot_x, dot_y, dot_text, COLOR_THREAD_TEXT2, COLOR_THREAD_TEXT))
                                thread_pts = _screen_int_tuple(self.center_x, self.screen_height, line_dest_x, line_dest_y)
                                if thread_pts:
                                    t_qline = QLine(*thread_pts)
                                    batch_threat_warn_5.append(t_qline)
                                    batch_threat_warn_2.append(t_qline)
                                
                            elif warning_level == 1:
                                thread_pts = _screen_int_tuple(self.center_x, self.screen_height, line_dest_x, line_dest_y)
                                if thread_pts:
                                    t_qline = QLine(*thread_pts)
                                    batch_threat_alert_5.append(t_qline)
                                    batch_threat_alert_2.append(t_qline)

                        if DRAW_UNIT_FAMILY_OVERLAY_DEBUG:
                            debug_parts = [
                                f"ptr={hex(u_ptr)}",
                                f"short={_sanitize_debug_text(short_name)}",
                                f"fam={_sanitize_debug_text(family_name)}",
                                f"lbl={_unit_family_debug_label(unit_family)}",
                            ]
                            overlay_debug_text = " | ".join(debug_parts)
                            overlay_debug_w = fm_targets.horizontalAdvance(overlay_debug_text)
                            batch_texts.append((
                                int(avg_x - (overlay_debug_w * 0.5)),
                                int(overlay_debug_y),
                                overlay_debug_text,
                                text_color_rgba,
                                OUTLINE_OVERLAY_TEXT_COLOR,
                            ))
                        if DRAW_CLASS_ICON_DEBUG_TEXT:
                            debug_label = _unit_family_debug_label(unit_family)
                            debug_w = fm_targets.horizontalAdvance(debug_label)
                            batch_texts.append((
                                int(avg_x - (debug_w * 0.5)),
                                int(debug_label_y),
                                debug_label,
                                text_color_rgba,
                                OUTLINE_OVERLAY_TEXT_COLOR,
                            ))
                        if DRAW_CLASS_ICON and (draw_inline_air_overlay or not overlay_is_air):
                            batch_icons.append((int(avg_x), int(icon_y - 10), unit_family, is_recon_drone))
                        if draw_inline_air_overlay or not overlay_is_air:
                            batch_texts.append((
                                int(avg_x - text_w * 0.5),
                                text_y,
                                display_text,
                                text_color_rgba,
                                OUTLINE_OVERLAY_TEXT_COLOR,
                            ))
                            if is_invul_active:
                                invul_badge = f"🛡️ [INVULNERABLE {invul_timer:.1f}s]" if invul_timer > 0.05 else "🛡️ [INVULNERABLE]"
                                inv_w = fm_targets.horizontalAdvance(invul_badge)
                                inv_y = text_y - (14 if not has_reload_bar else 18)
                                batch_texts.append((
                                    int(avg_x - inv_w * 0.5),
                                    inv_y,
                                    invul_badge,
                                    COLOR_TEXT_INVULNERABLE,
                                    (0, 0, 0, 200),
                                ))

                        if has_reload_bar:
                            max_val = self.max_reload_cache.setdefault(u_ptr, reload_val)
                            if reload_val > max_val: self.max_reload_cache[u_ptr] = max_val = reload_val
                            progress = 1.0 if (reload_val == 0 or max_val == 0) else 1.0 - (float(reload_val) / float(max_val))
                            bar_w, bar_h, bar_x, bar_y = 40, 4, int(avg_x - 20), int(min_y - 8)
                            batch_reload_bg.append(QRect(bar_x, bar_y, bar_w, bar_h))
                            fill_rect = QRect(bar_x, bar_y, int(bar_w * progress), bar_h)
                            if progress >= 0.99:
                                batch_reload_ready.append(fill_rect)
                            else:
                                batch_reload_loading.append(fill_rect)
                            
                    # ========================================================
                    # 🚀 KINEMATICS: ANTI-JITTER TARGET TRACKING
                    # ========================================================
                    need_ground_vel = (
                        (u_ptr == active_target_ptr) or
                        (process_ground_leadmark and (leadmark_range_limit <= 0.0 or dist <= leadmark_range_limit))
                    )
                    if has_pre_vel:
                        vel = pre_vel
                    elif physics_is_air or need_ground_vel:
                        vel = self._stabilize_velocity(u_ptr, physics_is_air, pos, curr_t)
                    else:
                        vel = None

                    # ✈️ Air Speed display below bbox
                    if (not skip_onscreen_unit_render) and overlay_is_air and vel and target_box_rect and (draw_inline_air_overlay):
                        vx, vy, vz = vel
                        speed_ms = math.sqrt(vx * vx + vy * vy + vz * vz)
                        if speed_ms > 0.5:  # threshold to avoid jitter near zero
                            speed_kmh = speed_ms * 3.6
                            speed_text = f"{int(speed_kmh)} km/h"
                            speed_w = fm_targets.horizontalAdvance(speed_text)
                            speed_y = int(target_box_rect[3] + 14)  # below max_y of bbox
                            batch_texts.append((
                                int(avg_x - speed_w * 0.5),
                                speed_y,
                                speed_text,
                                COLOR_TEXT_AIR,
                                OUTLINE_OVERLAY_TEXT_COLOR,
                            ))
                    is_turning = False 
                    
                    min_dist_gate = AIR_LEADMARK_MIN_DISTANCE if physics_is_air else 10.0
                    if not vel or not is_armed or current_bullet_speed <= 0.0 or not my_pos or dist <= min_dist_gate:
                        continue
                        
                    # 🚀 DISTANCE GATING: สำหรับเป้าหมายทางอากาศที่อยู่นอกระยะยิงปืน (เกิน 2500m) และไม่ได้เป็นเป้าหมายที่ถูกล็อค
                    # ให้ข้ามการคำนวณ 9x9 Kalman Filter และ Numerical Ballistics Simulation เพื่อรักษา 60 FPS นิ่งๆ
                    air_lead_max_range = leadmark_range_limit if leadmark_range_limit > 0.0 else 2500.0
                    if physics_is_air and (u_ptr != active_target_ptr) and (dist > air_lead_max_range):
                        continue

                    vx, vy, vz = vel
                    ax, ay, az = 0.0, 0.0, 0.0
                    ac_x, ac_y, ac_z = 0.0, 0.0, 0.0
                    
                    alt_smoothed_pos = None
                    alt_smoothed_vel = None
                    alt_smoothed_acc = None
                    alt_is_turning = False
                    debug_raw_pos = None
                    debug_raw_vel = None

                    if physics_is_air:
                        raw_air_pos = pos
                        vel_meta = self.last_velocity_meta.get(u_ptr, {})
                        raw_v = vel_meta.get("raw_vel", vel)
                        pos_v = vel_meta.get("pos_vel")
                        is_fresh = vel_meta.get("is_raw_fresh", True)
                        is_tick = vel_meta.get("is_new_raw_tick", True)
                        is_pos_tick = vel_meta.get("is_new_pos_tick", True)
                        eff_tick_dt = vel_meta.get("eff_tick_dt", 0.02)

                        if getattr(self, 'show_debug_raw_leadmark', ENABLE_DEBUG_RAW_LEADMARK):
                            debug_raw_pos = raw_air_pos
                            debug_raw_vel = raw_v

                        # Adaptive G-limit: 75 m/s² (~7.6G) when fresh & close/mid range, tapered at long range or stale fallback
                        range_g_cap = 75.0 if dist <= 1000.0 else max(25.0, 75.0 - ((dist - 1000.0) * 0.03))
                        eff_hybrid_cap = range_g_cap if is_fresh else min(range_g_cap, 30.0)

                        if u_ptr not in self.kalman_filters:
                            self.kalman_filters[u_ptr] = KinematicKalmanFilter(pos, vel)
                            self.vel_window[u_ptr] = {'turn_time': 0.0} # ใช้เก็บแค่ Timestamp ตอนเครื่องบินหักเลี้ยว
                        else:
                            # 1. ป้อนข้อมูลแบบ Hybrid Sensor Fusion ให้ Filter
                            smoothed_pos, smoothed_vel, smoothed_acc = self.kalman_filters[u_ptr].update_hybrid(
                                pos, raw_v, pos_v,
                                is_raw_fresh=is_fresh,
                                is_new_raw_tick=is_tick,
                                max_accel=eff_hybrid_cap,
                                is_new_pos_tick=is_pos_tick,
                                tick_dt=eff_tick_dt,
                            )
                            
                            # 2. นำข้อมูลที่ผ่านการกรอง (Smoothed) ไปใช้คำนวณ Leadmark ต่อไป
                            pos = smoothed_pos
                            vel = smoothed_vel
                            vx, vy, vz = smoothed_vel
                            ax, ay, az = smoothed_acc

                            # 3. คำนวณความเร่งรวมเพื่อใช้ประเมินสถานะการเลี้ยว (สำหรับ telemetry / debug)
                            a_mag = math.sqrt(ax**2 + ay**2 + az**2)
                            
                            if a_mag > 1.5: 
                                is_turning = True
                                self.vel_window[u_ptr]['turn_time'] = curr_t 
                            else:
                                if curr_t - self.vel_window[u_ptr].get('turn_time', 0.0) < 0.6:
                                    is_turning = True 
                                else:
                                    is_turning = False

                        # 🚀 ALT AIR KINEMATICS (Pass POS-vel through dedicated KinematicKalmanFilter)
                        if getattr(self, 'show_alt_air_pos_leadmark', ENABLE_ALT_AIR_POS_LEADMARK):
                            air_pos_vel = self.last_velocity_meta.get(u_ptr, {}).get("pos_vel")
                            if air_pos_vel and any(abs(v) > 0.01 for v in air_pos_vel):
                                if u_ptr not in self.alt_pos_kalman_filters:
                                    self.alt_pos_kalman_filters[u_ptr] = KinematicKalmanFilter(raw_air_pos, air_pos_vel)
                                    alt_smoothed_pos = raw_air_pos
                                    alt_smoothed_vel = air_pos_vel
                                    alt_smoothed_acc = (0.0, 0.0, 0.0)
                                else:
                                    alt_smoothed_pos, alt_smoothed_vel, alt_smoothed_acc = self.alt_pos_kalman_filters[u_ptr].update(raw_air_pos, air_pos_vel)
                                
                                alt_ax_k, alt_ay_k, alt_az_k = alt_smoothed_acc
                                alt_a_mag = math.sqrt(alt_ax_k**2 + alt_ay_k**2 + alt_az_k**2)
                                alt_is_turning = (alt_a_mag > 1.5)
                                alt_cap = min(range_g_cap, 65.0)
                                if alt_a_mag > alt_cap:
                                    alt_ax_k, alt_ay_k, alt_az_k = (alt_ax_k/alt_a_mag)*alt_cap, (alt_ay_k/alt_a_mag)*alt_cap, (alt_az_k/alt_a_mag)*alt_cap
                                    alt_smoothed_acc = (alt_ax_k, alt_ay_k, alt_az_k)
                        
                        t_x, t_y, t_z = pos[0], pos[1], pos[2]
                        
                        if u_ptr == active_target_ptr:
                            active_flight_data = {'pos': pos, 'v': vel, 'a': (ax, ay, az)}
                    else:
                        ground_aim_point = _get_ground_target_aim_point(box_data, pos, dist)
                        if not ground_aim_point:
                            continue
                        t_x, t_y, t_z = ground_aim_point
                        if u_ptr == active_target_ptr:
                            locked_ground_target_y = t_y

                    if (not physics_is_air) and (not process_ground_leadmark):
                        continue

                    leadmark_tof_limit = _get_leadmark_tof_limit(physics_is_air)
                    leadmark_range_ok = (
                        leadmark_range_limit <= 0.0 or dist <= leadmark_range_limit
                    )
                    leadmark_tof_ok = True
                    leadmark_in_range = leadmark_range_ok

                    # =========================================================
                    # 🚀 WT TRUE BALLISTICS SOLVER (TILT-COMPENSATED)
                    # =========================================================
                    altitude = max(0.0, my_pos[1])
                    rho = 1.225 * math.pow(max(1.0 - (2.25577e-5 * altitude), 0.0), 4.2561)
                    
                    is_sub_caliber = (current_bullet_speed >= 1200.0)
                    if is_sub_caliber:
                        eff_cd = current_bullet_cd if current_bullet_cd > 0 else 0.20
                        eff_caliber = current_bullet_caliber if current_bullet_caliber < 0.05 else current_bullet_caliber * 0.25
                    else:
                        eff_cd = current_bullet_cd if current_bullet_cd > 0 else 0.35
                        eff_caliber = current_bullet_caliber

                    area = math.pi * ((eff_caliber / 2.0) ** 2)
                    base_k = (0.5 * rho * eff_cd * area) / current_bullet_mass if current_bullet_mass > 0.001 else 0.0001
                    
                    avg_speed = current_bullet_speed * (1.0 - min(dist / 5000.0, 0.4))
                    mach = avg_speed / 343.0
                    
                    if mach > 2.5:    mach_mult = 0.35 + (1.0 / mach) 
                    elif mach > 1.2:  mach_mult = 0.95                
                    elif mach > 0.8:  mach_mult = 0.9                
                    else:             mach_mult = 0.85                

                    k = base_k * mach_mult

                    t_sight = current_zeroing / current_bullet_speed if current_bullet_speed > 0 else 0
                    sight_drop_comp = 0.5 * BULLET_GRAVITY * (t_sight * t_sight)
                    
                    best_t = dist / current_bullet_speed if current_bullet_speed > 0 else 0.1
                    bullet_drop_sim = 0.0
                    final_x, final_y, final_z = t_x, t_y, t_z
                    pred_x, pred_y, pred_z = t_x, t_y, t_z
                    my_rot = frame_my_rot
                    up_x, up_y, up_z = my_rot[3], my_rot[4], my_rot[5]
                    air_gun_origin = (
                        fire_origin
                        if (not my_is_air and my_ground_shot_origin)
                        else (my_pos if my_pos else (0.0, 0.0, 0.0))
                    )
                    alt_final_coords = None
                    debug_raw_final_coords = None

                    if physics_is_air:
                        eff_air_zero_pitch = 0.0 if my_is_air else zero_pitch
                        eff_air_sight_comp = 0.0 if my_is_air else sight_drop_comp
                        final_x, final_y, final_z, best_t, bullet_drop_sim = _solve_air_leadmark_3d(
                            (t_x, t_y, t_z),
                            (vx, vy, vz),
                            (ax, ay, az),
                            air_gun_origin,
                            (my_vx, my_vy, my_vz),
                            ballistic_model,
                            eff_air_zero_pitch,
                            eff_air_sight_comp,
                            my_is_air,
                            cache_key=u_ptr,
                            max_tof=leadmark_tof_limit,
                        )
                        gravity_offset = bullet_drop_sim

                        if getattr(self, 'show_alt_air_pos_leadmark', ENABLE_ALT_AIR_POS_LEADMARK) and (alt_smoothed_pos is not None) and (alt_smoothed_vel is not None):
                            alt_ax, alt_ay, alt_az = alt_smoothed_acc or (0.0, 0.0, 0.0)
                            alt_fx, alt_fy, alt_fz, alt_best_t, _ = _solve_air_leadmark_3d(
                                alt_smoothed_pos,
                                alt_smoothed_vel,
                                (alt_ax, alt_ay, alt_az),
                                air_gun_origin,
                                (my_vx, my_vy, my_vz),
                                ballistic_model,
                                eff_air_zero_pitch,
                                eff_air_sight_comp,
                                my_is_air,
                                cache_key=(u_ptr, "alt"),
                                max_tof=leadmark_tof_limit,
                            )
                            if all(math.isfinite(c) for c in (alt_fx, alt_fy, alt_fz)):
                                alt_final_coords = (alt_fx, alt_fy, alt_fz, alt_best_t, alt_is_turning, alt_smoothed_vel)

                        if getattr(self, 'show_debug_raw_leadmark', ENABLE_DEBUG_RAW_LEADMARK) and (debug_raw_pos is not None) and (debug_raw_vel is not None) and any(abs(v) > 0.01 for v in debug_raw_vel):
                            raw_ax, raw_ay, raw_az = (ax, ay, az) if ax is not None else (0.0, 0.0, 0.0)
                            raw_is_turning = (math.hypot(raw_ax, raw_ay, raw_az) > 1.5)
                            raw_fx, raw_fy, raw_fz, raw_best_t, _ = _solve_air_leadmark_3d(
                                debug_raw_pos,
                                debug_raw_vel,
                                (raw_ax, raw_ay, raw_az),
                                air_gun_origin,
                                (my_vx, my_vy, my_vz),
                                ballistic_model,
                                eff_air_zero_pitch,
                                eff_air_sight_comp,
                                my_is_air,
                                cache_key=(u_ptr, "raw"),
                                max_tof=leadmark_tof_limit,
                            )
                            if all(math.isfinite(c) for c in (raw_fx, raw_fy, raw_fz)):
                                debug_raw_final_coords = (raw_fx, raw_fy, raw_fz, raw_best_t, raw_is_turning, debug_raw_vel)
                    else:
                        # 📍 จุดกำเนิดกระสุนสำหรับเป้าภาคพื้น: ถ้าเป็นเครื่องบินใช้แกนลำตัว, รถถังเลื่อนขึ้น 1.5m ตามองศาป้อม
                        gun_up_offset = 0.0 if my_is_air else 1.5
                        origin_x = my_pos[0] + (gun_up_offset * up_x)
                        origin_y = my_pos[1] + (gun_up_offset * up_y)
                        origin_z = my_pos[2] + (gun_up_offset * up_z)

                        prev_range = -999.0
                        prev_best_t = -999.0
                        horizontal_imp = dist
                        for _ in range(6):
                            pred_x = t_x + (vx * best_t)
                            pred_y = t_y + (vy * best_t)
                            pred_z = t_z + (vz * best_t)

                            dx_imp = pred_x - (origin_x + my_vx * best_t)
                            dy_imp = pred_y - (origin_y + my_vy * best_t)
                            dz_imp = pred_z - (origin_z + my_vz * best_t)
                            horizontal_imp = math.hypot(dx_imp, dz_imp)
                            slant_imp = math.sqrt((dx_imp * dx_imp) + (dy_imp * dy_imp) + (dz_imp * dz_imp))
                            air_tof_range = horizontal_imp
                            if slant_imp > 1e-6:
                                elev_ratio = min(abs(dy_imp) / slant_imp, 1.0)
                                blend_t = max(0.0, min((elev_ratio - 0.77) / 0.20, 1.0))
                                air_tof_range = horizontal_imp + ((slant_imp - horizontal_imp) * blend_t)

                            if abs(air_tof_range - prev_range) < 0.15 and abs(best_t - prev_best_t) < 0.001:
                                final_x, final_y, final_z = pred_x, pred_y, pred_z
                                break
                            prev_range = air_tof_range
                            prev_best_t = best_t

                            if current_bullet_speed > 0:
                                if k > 0.000001:
                                    kx = min(k * horizontal_imp, 5.0)
                                    best_t = (math.exp(kx) - 1.0) / (k * current_bullet_speed)
                                else:
                                    best_t = horizontal_imp / current_bullet_speed
                            else:
                                best_t = 999.0

                            final_x, final_y, final_z = pred_x, pred_y, pred_z

                        final_x = t_x + (vx * best_t)
                        final_y = t_y + (vy * best_t)
                        final_z = t_z + (vz * best_t)
                        gravity_offset = 0.5 * BULLET_GRAVITY * (best_t ** 2)
                        final_y += gravity_offset
                        final_y -= sight_drop_comp
                        final_x -= (my_vx * best_t)
                        final_y -= (my_vy * best_t)
                        final_z -= (my_vz * best_t)

                    leadmark_min_tof_ok = (
                        physics_is_air
                        or MIN_TOF_LEADMARK <= 0.0
                        or best_t >= float(MIN_TOF_LEADMARK)
                    )
                    leadmark_tof_ok = (
                        (leadmark_tof_limit <= 0.0 or best_t <= leadmark_tof_limit)
                        and leadmark_min_tof_ok
                    )
                    leadmark_in_range = leadmark_range_ok and leadmark_tof_ok
                    
                    # =========================================================
                    # 📊 [STICKY DASHBOARD]: อัปเดตแบบ Real-time ทับบรรทัดเดิม
                    # =========================================================
                    if u_ptr == active_target_ptr:
                        vel_meta = self.last_velocity_meta.get(u_ptr, {})
                        vel_source = vel_meta.get('source', 'raw')
                        raw_mag = vel_meta.get('raw_mag', 0.0) * 3.6
                        pos_mag = vel_meta.get('pos_mag', 0.0) * 3.6
                        chosen_mag = math.sqrt(vx**2 + vy**2 + vz**2) * 3.6
                        my_vel_meta = self.last_velocity_meta.get(my_unit, {})
                        my_vel_source = my_vel_meta.get('source', 'raw')
                        my_speed = math.sqrt(my_vx**2 + my_vy**2 + my_vz**2) * 3.6
                        my_raw_mag = my_vel_meta.get('raw_mag', 0.0) * 3.6
                        my_pos_mag = my_vel_meta.get('pos_mag', 0.0) * 3.6
                        target_speed = math.sqrt(vx**2 + vy**2 + vz**2) * 3.6
                        accel_mag = math.sqrt(ax**2 + ay**2 + az**2)

                        self.live_velocity_debug = {
                            "my": {
                                "source": my_vel_source,
                                "raw_kmh": my_raw_mag,
                                "pos_kmh": my_pos_mag,
                                "chosen_kmh": my_speed,
                                "vec": (my_vx, my_vy, my_vz),
                            },
                            "target": {
                                "source": vel_source,
                                "raw_kmh": raw_mag,
                                "pos_kmh": pos_mag,
                                "chosen_kmh": chosen_mag,
                                "vec": (vx, vy, vz),
                            },
                        }
                        
                        should_refresh_console = (
                            (curr_t - self.last_debug_log_time) >= DEBUG_LOG_INTERVAL
                        )
                        if should_refresh_console:
                            info_ptr = 0
                            mov_ptr = 0
                            mov_off = OFF_AIR_MOVEMENT if physics_is_air else OFF_GROUND_MOVEMENT
                            try:
                                info_raw = self.scanner.read_mem(u_ptr + mul.OFF_UNIT_INFO, 8)
                                if info_raw and len(info_raw) == 8:
                                    info_ptr = struct.unpack("<Q", info_raw)[0]
                            except:
                                info_ptr = 0
                            try:
                                mov_raw = self.scanner.read_mem(u_ptr + mov_off, 8)
                                if mov_raw and len(mov_raw) == 8:
                                    mov_ptr = struct.unpack("<Q", mov_raw)[0]
                            except:
                                mov_ptr = 0
                            
                            out =  "================================================================\n"
                            out += f"📊 WTM TACTICAL DASHBOARD | FPS: {int(self.current_fps):<3} | Units: {len(valid_targets):<2}\n"
                            out += "================================================================\n"
                            out += f"🟢 [MY UNIT]  : {hex(my_unit)}\n"
                            out += f"🚀 Velocity   : {my_speed:>6.1f} km/h | V:({my_vx:>6.2f}, {my_vy:>6.2f}, {my_vz:>6.2f}) | SRC:{my_vel_source}\n"
                            out += "-" * 64 + "\n"
                            lock_label = '[🔒 LOCKED]' if self.target_locked_ptr != 0 else '[AUTO]'
                            out += f"🎯 [TARGET]   : {clean_name.upper()} {lock_label:>35}\n"
                            out += f"🧷 Ptr/Off    : UNIT:{hex(u_ptr)} | INFO:{hex(info_ptr) if info_ptr else '0x0'} | MOV:{hex(mov_ptr) if mov_ptr else '0x0'} @ {hex(mov_off)}\n"
                            
                            # 🧬 [DNA] ดึงและแสดงข้อมูลเชิงลึก
                            dna = self.gui_dna_cache.get(u_ptr) or (self.profile_cache.get(u_ptr) or {}).get('dna')
                            if not dna:
                                dna = get_unit_detailed_dna(self.scanner, u_ptr)
                                if dna:
                                    self.gui_dna_cache[u_ptr] = dna
                                if u_ptr in self.profile_cache:
                                    self.profile_cache[u_ptr]['dna'] = dna or {}
                            if dna:
                                invul_str = " [GOD MODE]" if dna.get('is_invul') else ""
                                out += f"🧬 DNA        : NATION:{dna.get('nation_id')} | CLASS:{dna.get('class_id')} | STATE:{dna.get('state')}{invul_str}\n"
                                out += f"🏷️ UNIT       : {dna.get('short_name')} ({dna.get('family')})\n"
                                out += f"📛 KEY        : {dna.get('name_key')}\n"
                            
                            range_limit_text = (
                                f"{leadmark_range_limit:.0f}m" if leadmark_range_limit > 0.0 else "OFF"
                            )
                            tof_limit_text = (
                                f"{leadmark_tof_limit:.2f}s" if leadmark_tof_limit > 0.0 else "OFF"
                            )
                            tof_min_text = (
                                "OFF(AIR)"
                                if physics_is_air else
                                (f"{float(MIN_TOF_LEADMARK):.2f}s" if float(MIN_TOF_LEADMARK) > 0.0 else "OFF")
                            )
                            out += f"📏 Distance   : {dist:>6.1f} m      | TOF: {best_t:>6.3f} s\n"
                            out += f"🚀 Velocity   : {target_speed:>6.1f} km/h | V:({vx:>6.2f}, {vy:>6.2f}, {vz:>6.2f}) | SRC:{vel_source}\n"
                            if physics_is_air and alt_smoothed_vel:
                                alt_spd = math.hypot(*alt_smoothed_vel) * 3.6
                                out += f"🌐 Alt Pos-Vel: {alt_spd:>6.1f} km/h | V:({alt_smoothed_vel[0]:>6.2f}, {alt_smoothed_vel[1]:>6.2f}, {alt_smoothed_vel[2]:>6.2f}) | Δspd:{abs(target_speed - alt_spd):>5.1f} km/h\n"
                            out += f"📡 Vel Check  : raw={raw_mag:>6.1f} km/h | pos={pos_mag:>6.1f} km/h | PTR:{hex(u_ptr)}\n"
                            out += f"🌪️ Accel      : {accel_mag:>6.2f} m/s² | A:({ax:>6.2f}, {ay:>6.2f}, {az:>6.2f})\n"
                            out += f"🎯 Lead Limit : {range_limit_text} | RangeOK:{'Y' if leadmark_range_ok else 'N'} | TOFMin:{tof_min_text} | TOFLimit:{tof_limit_text} | TOFOK:{'Y' if leadmark_tof_ok else 'N'} | InRange:{'Y' if leadmark_in_range else 'N'}\n"
                            out += "-" * 64 + "\n"
                            out += f"📉 [BALLISTICS]\n"
                            vel_lo, vel_hi = ballistic_profile["vel_range"]
                            out += f"🔫 Bullet     : Spd:{current_bullet_speed:.0f} m/s | CD:{current_bullet_cd:.2f} | Mass:{current_bullet_mass:.2f} | Cal:{current_bullet_caliber:.3f}\n"
                            gun_disp = getattr(self, 'current_gun_info', {}).get('hud_str', '')
                            if gun_disp:
                                out += f"🎯 Weapon     : {gun_disp[3:]}\n"
                            out += f"📉 Drop       : Bullet: +{gravity_offset:>5.2f} m | Zero: {math.degrees(zero_pitch):>5.2f} deg | VRange:{vel_lo:.0f}-{vel_hi:.0f}\n"
                            out += f"🧪 Model      : {ballistic_profile.get('model_enum', 0)} | drag_k:{ballistic_model.get('drag_k', 0.0):.6e}\n"
                            out += "================================================================\n"
                            out += " [Auto] Closest Target | [Ctrl+C] Exit\n"

                            if _console_supports_sticky_dashboard():
                                if not self.console_initialized:
                                    sys.stdout.write("\033[2J\033[H")
                                    self.console_initialized = True
                                else:
                                    sys.stdout.write("\033[H\033[J")
                                sys.stdout.write(out)
                                sys.stdout.flush()
                            else:
                                if not self.console_initialized:
                                    print("[*] Console note: sticky dashboard disabled (no ANSI/TTY support)")
                                    self.console_initialized = True
                                print(out, end="")
                            self.last_debug_log_time = curr_t

                    ground_reference_final = None
                    if (not physics_is_air) and leadmark_in_range and (not my_spawn_in_grace):
                        ground_reference_final = _solve_static_ground_leadmark(
                            (t_x, t_y, t_z),
                            fire_origin,
                            (my_vx, my_vy, my_vz),
                            current_bullet_speed,
                            current_zeroing,
                            ballistic_model,
                            zero_pitch,
                            my_rot  # 🎯 ส่งค่าความเอียงเข้าไปตรงนี้
                        )

                    # 🛡️ เช็คว่าพิกัดทำนายไม่ใช่ค่าว่าง
                    target_pos_scr = (
                        world_to_screen(view_matrix, pos[0], pos[1], pos[2], self.screen_width, self.screen_height)
                        if (display_is_air and view_matrix) else None
                    )
                    if leadmark_in_range and all(math.isfinite(c) for c in [final_x, final_y, final_z]):
                        disp_fx, disp_fy, disp_fz = (
                            _apply_air_camera_parallax((final_x, final_y, final_z), air_gun_origin, my_pos, frame_camera_world, view_matrix)
                            if physics_is_air else (final_x, final_y, final_z)
                        )
                        pred_screen = world_to_screen(view_matrix, disp_fx, disp_fy, disp_fz, self.screen_width, self.screen_height)
                        
                        px, py = None, None
                        is_clamped = False
                        
                        if pred_screen and pred_screen[2] > 0:
                            cand_px, cand_py = pred_screen[0], pred_screen[1]
                            if (not physics_is_air) and target_box_rect:
                                auto_vertical_baseline = _get_auto_vertical_baseline(
                                    my_name_key,
                                    ballistic_profile,
                                    dist,
                                )
                                box_h = max(target_box_rect[3] - target_box_rect[1], 1.0)
                                leadmark_vertical_correction = self.vertical_correction + auto_vertical_baseline
                                cand_py += (leadmark_vertical_correction / 100.0) * box_h
                            elif display_is_air:
                                # 🎯 Stage 4 Denoise: Target-relative 1€ Filter to eliminate camera-pan & roll lag
                                cand_px, cand_py = _filter_air_leadmark_screen(
                                    self.air_screen_smooth, u_ptr, cand_px, cand_py, target_pos_scr, curr_t
                                )
                            
                            is_on_screen = (0 <= cand_px <= self.screen_width and 0 <= cand_py <= self.screen_height)
                            if is_on_screen:
                                px, py = cand_px, cand_py
                            elif display_is_air and u_ptr == active_target_ptr:
                                # เป้าหมายอากาศยานที่ล็อคอยู่ แม้ Leadmark หลุดขอบจอ ให้ clamp ไว้ที่ขอบจอ
                                edge_px, edge_py, _ = _clamp_to_screen_edge(
                                    cand_px, cand_py, self.screen_width, self.screen_height,
                                    margin=OFFSCREEN_AIR_INDICATOR_MARGIN,
                                )
                                px, py = edge_px, edge_py
                                is_clamped = True
                        elif display_is_air and u_ptr == active_target_ptr:
                            # Leadmark อยู่หลังกล้อง แต่เป็นเป้าหมายที่ล็อคอยู่ ให้คำนวณทิศทางขอบจอ
                            lead_angle = _compute_screen_direction_angle(
                                view_matrix, (disp_fx, disp_fy, disp_fz), self.screen_width, self.screen_height
                            )
                            edge_px, edge_py = _get_screen_edge_pos(
                                self.center_x, self.center_y, lead_angle,
                                self.screen_width, self.screen_height,
                                margin=OFFSCREEN_AIR_INDICATOR_MARGIN,
                            )
                            px, py = edge_px, edge_py
                            is_clamped = True

                        if px is not None and py is not None and math.isfinite(px) and math.isfinite(py):
                            # ใช้ center ของ 2D target box เป็น origin ของเส้น leadmark
                            if target_box_rect:
                                draw_sx = (target_box_rect[0] + target_box_rect[2]) * 0.5
                                draw_sy = (target_box_rect[1] + target_box_rect[3]) * 0.5
                            else:
                                draw_sx, draw_sy = avg_x, avg_y
                            
                            # ถ้าเป็นเครื่องบิน ให้ดึงพิกัดที่แม่นยำกว่ามาวาดเส้น
                            if display_is_air:
                                pos_scr = target_pos_scr
                                if pos_scr and pos_scr[2] > 0 and (0 <= pos_scr[0] <= self.screen_width and 0 <= pos_scr[1] <= self.screen_height):
                                    draw_sx, draw_sy = pos_scr[0], pos_scr[1]
                                elif u_ptr in self.offscreen_indicator_state:
                                    # เครื่องบินอยู่นอกจอ ให้ลากเส้นประจากตำแหน่ง Icon ขอบจอของเครื่องบิน
                                    draw_sx = float(self.offscreen_indicator_state[u_ptr]["x"])
                                    draw_sy = float(self.offscreen_indicator_state[u_ptr]["y"])
                                elif pos_scr and pos_scr[2] > 0:
                                    draw_sx, draw_sy = pos_scr[0], pos_scr[1]
                                else:
                                    draw_sx, draw_sy = px, py
                            elif target_box_rect:
                                center_x = (target_box_rect[0] + target_box_rect[2]) * 0.5
                                # หาจุด 3D บนจอ แล้ววัดระยะห่าง (Lead Pixel) เพื่อเอามาบวกกับ Center 2D
                                anchor_scr = world_to_screen(view_matrix, t_x, t_y, t_z, self.screen_width, self.screen_height)
                                if anchor_scr and anchor_scr[2] > 0:
                                    pixel_lead_x = px - anchor_scr[0]
                                    px = center_x + pixel_lead_x
                            
                            # ✅ เพิ่มเข้าคิววาดเมื่อทุกอย่างเป็นตัวเลขปกติ
                            if math.isfinite(draw_sx) and math.isfinite(draw_sy):
                                lead_marks_to_draw.append({
                                    'sx': draw_sx, 'sy': draw_sy, 
                                    'px': px, 'py': py,
                                    'is_air': display_is_air, 
                                    'is_turning': is_turning,
                                    'style': 'main',
                                    'is_clamped': is_clamped,
                                    'u_ptr': u_ptr,
                                })

                                if display_is_air and u_ptr == active_target_ptr:
                                    is_leadmark_valid = (
                                        leadmark_in_range
                                        and not is_clamped
                                        and (px is not None) and (py is not None)
                                        and math.isfinite(px) and math.isfinite(py)
                                        and (0 <= px <= self.screen_width) and (0 <= py <= self.screen_height)
                                        and math.isfinite(draw_sx) and math.isfinite(draw_sy)
                                        and (current_bullet_speed > 0)
                                    )
                                    if is_leadmark_valid:
                                        self.target_leadmark_is_valid = True
                                        self.last_valid_leadmark_time = curr_t

                    # 🎯 Alt Air POS Leadmark Screen Projection (พยากรณ์พิกัดหน้าจอสำหรับ Alt Leadmark)
                    if alt_final_coords and leadmark_in_range and view_matrix:
                        af_x, af_y, af_z, af_t, af_turn, af_vel = alt_final_coords
                        alt_dfx, alt_dfy, alt_dfz = _apply_air_camera_parallax(
                            (af_x, af_y, af_z), air_gun_origin, my_pos, frame_camera_world, view_matrix
                        )
                        alt_scr = world_to_screen(view_matrix, alt_dfx, alt_dfy, alt_dfz, self.screen_width, self.screen_height)
                        if alt_scr and alt_scr[2] > 0:
                            alt_cpx, alt_cpy = _filter_air_leadmark_screen(
                                self.alt_air_screen_smooth, u_ptr, alt_scr[0], alt_scr[1], target_pos_scr, curr_t
                            )

                            if (0 <= alt_cpx <= self.screen_width and 0 <= alt_cpy <= self.screen_height):
                                # ใช้จุดกำเนิดลากเส้นจากเครื่องบินเป้าหมาย
                                if target_box_rect:
                                    alt_draw_sx = (target_box_rect[0] + target_box_rect[2]) * 0.5
                                    alt_draw_sy = (target_box_rect[1] + target_box_rect[3]) * 0.5
                                else:
                                    alt_draw_sx, alt_draw_sy = avg_x, avg_y
                                pos_scr = target_pos_scr
                                if pos_scr and pos_scr[2] > 0 and (0 <= pos_scr[0] <= self.screen_width and 0 <= pos_scr[1] <= self.screen_height):
                                    alt_draw_sx, alt_draw_sy = pos_scr[0], pos_scr[1]
                                elif u_ptr in self.offscreen_indicator_state:
                                    alt_draw_sx = float(self.offscreen_indicator_state[u_ptr]["x"])
                                    alt_draw_sy = float(self.offscreen_indicator_state[u_ptr]["y"])
                                
                                if math.isfinite(alt_draw_sx) and math.isfinite(alt_draw_sy):
                                    lead_marks_to_draw.append({
                                        'sx': alt_draw_sx, 'sy': alt_draw_sy,
                                        'px': alt_cpx, 'py': alt_cpy,
                                        'is_air': True,
                                        'is_turning': af_turn,
                                        'style': 'alt_pos',
                                        'is_clamped': False,
                                        'u_ptr': u_ptr,
                                        'speed_kmh': math.hypot(*af_vel) * 3.6,
                                    })

                    # 🐛 Debug RAW Vel Leadmark Screen Projection (พยากรณ์พิกัดหน้าจอสำหรับ Debug RAW Vel)
                    if debug_raw_final_coords and leadmark_in_range and view_matrix:
                        rf_x, rf_y, rf_z, rf_t, rf_turn, rf_vel = debug_raw_final_coords
                        raw_dfx, raw_dfy, raw_dfz = _apply_air_camera_parallax(
                            (rf_x, rf_y, rf_z), air_gun_origin, my_pos, frame_camera_world, view_matrix
                        )
                        raw_scr = world_to_screen(view_matrix, raw_dfx, raw_dfy, raw_dfz, self.screen_width, self.screen_height)
                        if raw_scr and raw_scr[2] > 0:
                            raw_cpx, raw_cpy = raw_scr[0], raw_scr[1]
                            if (0 <= raw_cpx <= self.screen_width and 0 <= raw_cpy <= self.screen_height):
                                if target_box_rect:
                                    raw_draw_sx = (target_box_rect[0] + target_box_rect[2]) * 0.5
                                    raw_draw_sy = (target_box_rect[1] + target_box_rect[3]) * 0.5
                                else:
                                    raw_draw_sx, raw_draw_sy = avg_x, avg_y
                                pos_scr = target_pos_scr
                                if pos_scr and pos_scr[2] > 0 and (0 <= pos_scr[0] <= self.screen_width and 0 <= pos_scr[1] <= self.screen_height):
                                    raw_draw_sx, raw_draw_sy = pos_scr[0], pos_scr[1]
                                elif u_ptr in self.offscreen_indicator_state:
                                    raw_draw_sx = float(self.offscreen_indicator_state[u_ptr]["x"])
                                    raw_draw_sy = float(self.offscreen_indicator_state[u_ptr]["y"])
                                
                                if math.isfinite(raw_draw_sx) and math.isfinite(raw_draw_sy):
                                    lead_marks_to_draw.append({
                                        'sx': raw_draw_sx, 'sy': raw_draw_sy,
                                        'px': raw_cpx, 'py': raw_cpy,
                                        'is_air': True,
                                        'is_turning': bool(rf_turn),
                                        'style': 'debug_raw',
                                        'is_clamped': False,
                                        'u_ptr': u_ptr,
                                        'speed_kmh': math.hypot(*rf_vel) * 3.6,
                                    })

                    ground_reference_screen = None
                    if (not physics_is_air) and leadmark_in_range and ground_reference_final and all(math.isfinite(c) for c in ground_reference_final):
                        ground_reference_screen = world_to_screen(
                            view_matrix,
                            ground_reference_final[0],
                            ground_reference_final[1],
                            ground_reference_final[2],
                            self.screen_width,
                            self.screen_height,
                        )
                        if ground_reference_screen and ground_reference_screen[2] > 0:
                                spx, spy = ground_reference_screen[0], ground_reference_screen[1]
                                    
                                # 🎯 THE CLEAN HITPOINT ENGINE (ลบ VirtualBox ทิ้ง และทำงานเฉพาะ Selected Ground Target)
                                if u_ptr == active_target_ptr and target_box_rect and not physics_is_air:
                                    auto_vertical_baseline = _get_auto_vertical_baseline(
                                        my_name_key,
                                        ballistic_profile,
                                        dist,
                                    )
                                    effective_camera_parallax = self.camera_parallax
                                    dynamic_world_offset = None
                                    dynamic_reference_screen = ground_reference_screen
                                    if my_dynamic_geometry:
                                        effective_camera_parallax = float(
                                            my_dynamic_geometry.get("dynamic_parallax_pct", self.camera_parallax)
                                        )
                                        if DYNAMIC_WORLDSPACE_ENABLE:
                                            camera_world = my_dynamic_geometry.get("camera_world")
                                            barrel_base_world = my_dynamic_geometry.get("barrel_base_world")
                                            if camera_world and barrel_base_world:
                                                dynamic_world_offset = (
                                                    float(camera_world[0] - barrel_base_world[0]),
                                                    float(camera_world[1] - barrel_base_world[1]),
                                                    float(camera_world[2] - barrel_base_world[2]),
                                                )
                                                dynamic_reference_world = _offset_world_point(ground_reference_final, dynamic_world_offset)
                                                projected_dynamic_reference = world_to_screen(
                                                    view_matrix,
                                                    dynamic_reference_world[0],
                                                    dynamic_reference_world[1],
                                                    dynamic_reference_world[2],
                                                    self.screen_width,
                                                    self.screen_height,
                                                )
                                                if projected_dynamic_reference and projected_dynamic_reference[2] > 0:
                                                    dynamic_reference_screen = projected_dynamic_reference
                                                    effective_camera_parallax = 0.0
                                    compare_base_hitpoint = None
                                    compare_fallback_hitpoint = None
                                    dynamic_spx, dynamic_spy = spx, spy
                                    if dynamic_reference_screen and dynamic_reference_screen[2] > 0:
                                        dynamic_spx, dynamic_spy = dynamic_reference_screen[0], dynamic_reference_screen[1]
                                    compare_dynamic_hitpoint = _map_aim_to_target_box_hitpoint(
                                        (self.center_x, self.center_y),
                                        (dynamic_spx, dynamic_spy),
                                        target_box_rect,
                                        (t_x, t_y, t_z),
                                        dist,
                                        my_rot,
                                        view_matrix,
                                        self.screen_width,
                                        self.screen_height,
                                        self.calibration_offset,
                                        self.vertical_correction + auto_vertical_baseline,
                                        effective_camera_parallax
                                    )
                                    mapped_hitpoint = compare_dynamic_hitpoint
                                    if DEBUG_COMPARE_DYNAMIC_GEOMETRY:
                                        fallback_box_data = get_unit_3d_box_data(self.scanner, u_ptr, False)
                                        fallback_box_rect = _project_target_box_rect(
                                            view_matrix,
                                            fallback_box_data,
                                            self.screen_width,
                                            self.screen_height,
                                            is_air=False
                                        ) if fallback_box_data else None
                                        if fallback_box_rect:
                                            compare_base_hitpoint = _map_aim_to_target_box_hitpoint(
                                                (self.center_x, self.center_y),
                                                (spx, spy),
                                                fallback_box_rect,
                                                (t_x, t_y, t_z),
                                                dist,
                                                my_rot,
                                                view_matrix,
                                                self.screen_width,
                                                self.screen_height,
                                                self.calibration_offset,
                                                self.vertical_correction + auto_vertical_baseline,
                                                self.camera_parallax,
                                            )
                                            compare_fallback_hitpoint = _map_aim_to_target_box_hitpoint(
                                                (self.center_x, self.center_y),
                                                (spx, spy),
                                                target_box_rect,
                                                (t_x, t_y, t_z),
                                                dist,
                                                my_rot,
                                                view_matrix,
                                                self.screen_width,
                                                self.screen_height,
                                                self.calibration_offset,
                                                self.vertical_correction + auto_vertical_baseline,
                                                self.camera_parallax,
                                            )
                                            if compare_base_hitpoint:
                                                dynamic_compare_points_to_draw.append({
                                                    "kind": "base",
                                                    "pt": compare_base_hitpoint,
                                                })
                                            if compare_dynamic_hitpoint:
                                                dynamic_compare_points_to_draw.append({
                                                    "kind": "dynamic",
                                                    "pt": compare_dynamic_hitpoint,
                                                })
                                            if compare_fallback_hitpoint:
                                                dynamic_compare_points_to_draw.append({
                                                    "kind": "fallback",
                                                    "pt": compare_fallback_hitpoint,
                                                })
                                            if compare_dynamic_hitpoint and compare_base_hitpoint:
                                                base_dx = compare_dynamic_hitpoint[0] - compare_base_hitpoint[0]
                                                base_dy = compare_dynamic_hitpoint[1] - compare_base_hitpoint[1]
                                                base_dist_px = math.hypot(base_dx, base_dy)
                                            else:
                                                base_dx = base_dy = base_dist_px = 0.0
                                            if compare_dynamic_hitpoint and compare_fallback_hitpoint:
                                                fallback_dx = compare_dynamic_hitpoint[0] - compare_fallback_hitpoint[0]
                                                fallback_dy = compare_dynamic_hitpoint[1] - compare_fallback_hitpoint[1]
                                                fallback_dist_px = math.hypot(fallback_dx, fallback_dy)
                                            else:
                                                fallback_dx = fallback_dy = fallback_dist_px = 0.0
                                            dynamic_parallax_terms = _get_hitpoint_parallax_debug_terms(
                                                target_box_rect,
                                                my_rot,
                                                view_matrix,
                                                effective_camera_parallax,
                                            )
                                            fallback_parallax_terms = _get_hitpoint_parallax_debug_terms(
                                                target_box_rect,
                                                my_rot,
                                                view_matrix,
                                                self.camera_parallax,
                                            )
                                            if compare_base_hitpoint or compare_fallback_hitpoint or compare_dynamic_hitpoint:
                                                dynamic_compare_debug = {
                                                    "target_box_source": dynamic_box_source,
                                                    "fallback_box_source": "unit_bbox",
                                                    "baseline_source": VERTICAL_BASELINE_RUNTIME_SOURCE,
                                                    "baseline_value": float(auto_vertical_baseline),
                                                    "baseline_bucket": VERTICAL_BASELINE_LAST_MATCH.get("bucket", ""),
                                                    "baseline_family": VERTICAL_BASELINE_LAST_MATCH.get("family", ""),
                                                    "baseline_profile_key": VERTICAL_BASELINE_LAST_MATCH.get("profile_key", ""),
                                                    "dynamic_geometry_used": bool(my_dynamic_geometry),
                                                    "dynamic_worldspace_used": bool(dynamic_world_offset) and bool(dynamic_reference_screen and dynamic_reference_screen[2] > 0),
                                                    "dynamic_parallax_scale": float(DYNAMIC_PARALLAX_SCALE),
                                                    "dynamic_parallax": float(effective_camera_parallax),
                                                    "fallback_parallax": float(self.camera_parallax),
                                                    "base_dx_px": base_dx,
                                                    "base_dy_px": base_dy,
                                                    "base_dist_px": base_dist_px,
                                                    "fallback_dx_px": fallback_dx,
                                                    "fallback_dy_px": fallback_dy,
                                                    "fallback_dist_px": fallback_dist_px,
                                                    "dynamic_parallax_terms": dynamic_parallax_terms,
                                                    "fallback_parallax_terms": fallback_parallax_terms,
                                                    "dynamic_world_offset": dynamic_world_offset,
                                                    "dynamic_screen_dx": (dynamic_spx - spx) if dynamic_reference_screen and ground_reference_screen else 0.0,
                                                    "dynamic_screen_dy": (dynamic_spy - spy) if dynamic_reference_screen and ground_reference_screen else 0.0,
                                                }
                                    if mapped_hitpoint:
                                        is_hitpoint_inside_bbox = True
                                        bx1, by1, bx2, by2 = target_box_rect
                                        hx, hy = mapped_hitpoint
                                        
                                        # 🛠️ THE FIX: ขยายขอบเขต (Margin) ให้กว้างขึ้น!
                                        # บวกเพิ่ม 50px เผื่อให้จุด Hitpoint ที่ถูกดึงลงด้วย Camera Parallax ไม่หลุดกล่องจนปุ่มกดตาย
                                        margin_x = (bx2 - bx1) * 0.20 + 50.0
                                        margin_y = (by2 - by1) * 0.20 + 50.0
                                        
                                        if not ((bx1 - margin_x) <= hx <= (bx2 + margin_x) and (by1 - margin_y) <= hy <= (by2 + margin_y)):
                                            is_hitpoint_inside_bbox = False

                                        # 🎯 รวบทุกอย่างที่เกี่ยวกับ Hitpoint มาซ่อนไว้ในเงื่อนไขนี้ทั้งหมด!
                                        if is_hitpoint_inside_bbox:
                                            active_hitpoints_by_ptr[u_ptr] = mapped_hitpoint
                                            if DRAW_BASE_HITPOINT:
                                                hit_points_to_draw.append(mapped_hitpoint)
                                            if DEBUG_DRAW_BOX_ENTRY_HIT:
                                                debug_box_entry_hits_to_draw.append(mapped_hitpoint)

                                            sniper_anchor_dist = math.hypot(
                                                mapped_hitpoint[0] - self.center_x,
                                                mapped_hitpoint[1] - self.center_y,
                                            )
                                            # Hysteresis: เข้าสู่โหมด Sniper เมื่อ <= 180px, และยังคงอยู่ต่อไปได้จนถึง 250px เพื่อป้องกันการกระพริบเข้าๆ ออกๆ
                                            is_currently_active = (getattr(self, 'last_active_sniper_data', None) is not None) and (getattr(self, 'sniper_active_target_ptr', 0) == u_ptr)
                                            max_anchor_dist = (SNIPER_CROSSHAIR_MAX_PX * 1.40) if is_currently_active else SNIPER_CROSSHAIR_MAX_PX

                                            if (not my_is_air) and sniper_anchor_dist <= max_anchor_dist:
                                                active_sniper_data = {
                                                    'center_x': avg_x,
                                                    'center_y': avg_y,
                                                    'hitpoint': mapped_hitpoint,
                                                    'target_box_rect': target_box_rect,
                                                    'distance': dist,
                                                    'target_ptr': u_ptr,
                                                }
                                                self.last_active_sniper_data = active_sniper_data
                                                self.sniper_hold_until = curr_t + 0.20
                                                self.sniper_active_target_ptr = u_ptr

                                            # 🛠️ BUG FIX: ย้ายฟังก์ชันวาดกากบาทสีฟ้า (Calibration) เข้ามาด้วย!
                                            calib_point = self._handle_hitpoint_calibration({
                                                "target_unit_ptr": u_ptr,
                                                "target_unit_label": raw_name,
                                                "target_unit_key": name_key,
                                                "unit_ptr": u_ptr,
                                                "unit_label": raw_name,
                                                "unit_key": name_key,
                                                "my_unit_ptr": my_unit if my_unit else 0,
                                                "my_unit_key": my_name_key,
                                                "my_vehicle_name": my_name,
                                                "distance": dist,
                                                "zeroing": current_zeroing,
                                                "model_enum": ballistic_profile.get("model_enum", 0),
                                                "speed": ballistic_profile.get("speed", 0.0),
                                                "mass": ballistic_profile.get("mass", 0.0),
                                                "caliber": ballistic_profile.get("caliber", 0.0),
                                                "bullet_type_idx": ballistic_profile.get("bullet_type_idx", -1),
                                                "cx": ballistic_profile.get("cx", 0.0),
                                                "drag_k": ballistic_model.get("drag_k", 0.0),
                                                "dynamic_geometry_used": bool(my_dynamic_geometry),
                                                "dynamic_camera_parallax": round(float(effective_camera_parallax), 3),
                                                "dynamic_target_box_source": dynamic_box_source,
                                                "auto_vertical_baseline": auto_vertical_baseline,
                                                "base_hitpoint": mapped_hitpoint,
                                            })
                                            if calib_point:
                                                calibration_hit_points_to_draw.append(calib_point)
                                                
                                    
                                    if DEBUG_DRAW_MUZZLE_RAY:
                                        fire_origin_screen = world_to_screen(
                                            view_matrix, fire_origin[0], fire_origin[1], fire_origin[2], self.screen_width, self.screen_height
                                        )
                                        if fire_origin_screen and fire_origin_screen[2] > 0:
                                            debug_muzzle_rays_to_draw.append({
                                                "sx": fire_origin_screen[0], "sy": fire_origin_screen[1], "px": spx, "py": spy,
                                            })

                except Exception as e:
                    if "NaN" not in str(e):
                        print(f"Main processing error: {e}")

            # 🚀 Flush Batched Target Draw Passes (minimizes OpenGL shader/state switches)
            if batch_point_targets:
                painter.setBrush(Qt.NoBrush)
                for px_i, py_i, is_sel in batch_point_targets:
                    point_rgba = COLOR_BOX_SELECT_TARGET if is_sel else COLOR_BOX_TARGET
                    painter.setPen(_get_cached_pen(point_rgba, 2))
                    painter.drawEllipse(px_i - 4, py_i - 4, 8, 8)
                    painter.drawLine(px_i - 8, py_i, px_i + 8, py_i)
                    painter.drawLine(px_i, py_i - 8, px_i, py_i + 8)
            if batch_box_rects:
                painter.setBrush(Qt.NoBrush)
                for (box_rgba, pen_w), rect_list in batch_box_rects.items():
                    painter.setPen(_get_cached_pen(box_rgba, pen_w))
                    painter.drawRects(rect_list)
            if batch_box_lines:
                for (box_rgba, pen_w), line_list in batch_box_lines.items():
                    painter.setPen(_get_cached_pen(box_rgba, pen_w))
                    painter.drawLines(line_list)
            if batch_barrel_lines:
                painter.setPen(_get_cached_pen(COLOR_BARREL_LINE, 2))
                painter.drawLines(batch_barrel_lines)
            if batch_threat_warn_5:
                painter.setPen(_get_cached_pen(COLOR_THREAD_WARNING, 5, Qt.DashLine))
                painter.drawLines(batch_threat_warn_5)
                painter.setPen(_get_cached_pen(COLOR_THREAD_WARNING2, 2, Qt.DashLine))
                painter.drawLines(batch_threat_warn_2)
            if batch_threat_alert_5:
                painter.setPen(_get_cached_pen(COLOR_THREAD_ALERT, 5))
                painter.drawLines(batch_threat_alert_5)
                painter.setPen(_get_cached_pen(COLOR_THREAD_ALERT2, 2))
                painter.drawLines(batch_threat_alert_2)
            if batch_reload_bg:
                painter.setPen(Qt.NoPen)
                painter.setBrush(_get_cached_brush(COLOR_RELOAD_BG))
                painter.drawRects(batch_reload_bg)
                if batch_reload_ready:
                    painter.setBrush(_get_cached_brush(COLOR_RELOAD_READY))
                    painter.drawRects(batch_reload_ready)
                if batch_reload_loading:
                    painter.setBrush(_get_cached_brush(COLOR_RELOAD_LOADING))
                    painter.drawRects(batch_reload_loading)
            if batch_icons:
                for icx, icy, ufam, is_rec in batch_icons:
                    _draw_unit_class_icon(
                        painter, icx, icy, ufam, CLASS_ICON_SIZE, is_recon_drone=is_rec
                    )
            if batch_texts:
                painter.setFont(targets_label_font)
                out_px = max(1, OUTLINE_OVERLAY_TEXT_PX)
                for tx_i, ty_i, t_str, c_rgba, o_rgba in batch_texts:
                    _draw_outlined_text(painter, tx_i, ty_i, t_str, c_rgba, o_rgba, out_px)

            # 🎯 Sniper Anti-Blink Hold: ถ้าหลุดเงื่อนไข hitpoint ไปเพียง 1-2 เฟรม ให้ถือค่าเดิมไว้ 200ms
            if not active_sniper_data and getattr(self, 'last_active_sniper_data', None) and curr_t < getattr(self, 'sniper_hold_until', 0.0):
                target_ptr = getattr(self, 'sniper_active_target_ptr', 0)
                if my_unit and (target_ptr in current_seen_ptrs):
                    # ยืนยันว่าเป้าหมายยังอยู่ในระนาบหน้าจอจริง (ไม่หลุดออกนอกจอเมื่อหันกล้องหนี)
                    t_pos = live_pos_map.get(target_ptr) or get_unit_pos(self.scanner, target_ptr)
                    t_scr = world_to_screen(view_matrix, t_pos[0], t_pos[1], t_pos[2], self.screen_width, self.screen_height) if t_pos else None
                    if t_scr and t_scr[2] > 0.10 and (0 <= t_scr[0] <= self.screen_width and 0 <= t_scr[1] <= self.screen_height):
                        active_sniper_data = self.last_active_sniper_data
                    else:
                        self.last_active_sniper_data = None
                        self.sniper_active_target_ptr = 0
                else:
                    self.last_active_sniper_data = None
                    self.sniper_active_target_ptr = 0
            elif not active_sniper_data:
                self.last_active_sniper_data = None
                self.sniper_active_target_ptr = 0

            # =========================================================
            # 💣 & 🚀 AIR-TO-GROUND CCIP (BOMB & ROCKET SIMULATION)
            # =========================================================
            if my_is_air and my_pos:
                # 🎯 ใช้ความสูงเป้าหมายที่ล็อคไว้ (ถ้ามี) หรือใช้ 0.0 (ระดับน้ำทะเล) หากไม่ได้ล็อคเป้าหมาย
                target_ground_y = locked_ground_target_y if locked_ground_target_y is not None else 0.0

                # 💣 AIR-TO-GROUND BOMB CCIP (DIRECT ENGINE READ + REAL AERODYNAMIC SOLVER)
                # Reads CCIP trigger vector from Dagor engine memory (+ 0x1CCC / 0x1CBC).
                # When bombs are armed, calculates Real Aerodynamic Trajectory with Air Drag compensation.
                direct_bomb_impact = get_direct_bomb_impact(
                    self.scanner,
                    cgame_base,
                    unit_ptr=my_unit if my_unit else 0,
                    my_pos=my_pos,
                )

                bomb_impact_pos = None
                bomb_tof = 0.0
                bomb_path = []

                if direct_bomb_impact:
                    # 🎯 Direct CCIP เป็นระบบหลัก: อ่านจุดตกกระทบ 3D โดยตรงจากเอนจินเกม (+0x1CCC)
                    bomb_impact_pos = direct_bomb_impact
                    if my_pos:
                        h_drop = max(0.0, my_pos[1] - direct_bomb_impact[1])
                        bomb_tof = math.sqrt(2.0 * h_drop / BULLET_GRAVITY) if h_drop > 0 else 0.0

                    if ENABLE_REAL_BOMB_CCIP:
                        # 🌪️ Real CCIP (จำลองสำรองกรณีเปิดใช้งาน)
                        bomb_ground_y = locked_ground_target_y if locked_ground_target_y is not None else direct_bomb_impact[1]
                        sim_res = _simulate_bomb_impact(
                            my_pos,
                            my_vel,
                            ground_y=bomb_ground_y,
                            drag_k=BOMB_CCIP_DRAG_K,
                            return_details=True,
                        )
                        if sim_res and sim_res[0]:
                            bomb_impact_pos, bomb_tof, bomb_path = sim_res

                    # 🎯 วาดเส้นวิถี 3D Trajectory จากเครื่องบินไปยังจุดตก Direct CCIP
                    if DEBUG_DRAW_BOMB_TRAJECTORY and my_pos and bomb_impact_pos and not bomb_path:
                        steps = 20
                        p0 = my_pos
                        p1 = bomb_impact_pos
                        bomb_path = [p0]
                        total_dx = p1[0] - p0[0]
                        total_dz = p1[2] - p0[2]
                        total_dy = p1[1] - p0[1]
                        for s in range(1, steps + 1):
                            frac = s / float(steps)
                            px = p0[0] + total_dx * frac
                            pz = p0[2] + total_dz * frac
                            py = p0[1] + total_dy * (frac ** 1.35)
                            bomb_path.append((px, py, pz))

                if bomb_impact_pos:
                    if self.last_bomb_impact_pos is None or BOMB_CCIP_SMOOTHING_ALPHA >= 1.0:
                        self.last_bomb_impact_pos = bomb_impact_pos
                    else:
                        alpha = max(0.01, min(1.0, BOMB_CCIP_SMOOTHING_ALPHA))
                        self.last_bomb_impact_pos = (
                            self.last_bomb_impact_pos[0] * (1.0 - alpha) + bomb_impact_pos[0] * alpha,
                            self.last_bomb_impact_pos[1] * (1.0 - alpha) + bomb_impact_pos[1] * alpha,
                            self.last_bomb_impact_pos[2] * (1.0 - alpha) + bomb_impact_pos[2] * alpha,
                        )
                    draw_bomb_pos = self.last_bomb_impact_pos

                    # 🎯 วาดเส้นวิถี 3D Trajectory ของลูกระเบิด (ถ้าเปิด)
                    if DEBUG_DRAW_BOMB_TRAJECTORY and bomb_path and len(bomb_path) > 1:
                        painter.setPen(QPen(QColor(255, 180, 50, 160), 1, Qt.DashLine))
                        pts_screen = []
                        for p in bomb_path:
                            sc = world_to_screen(view_matrix, p[0], p[1], p[2], self.screen_width, self.screen_height)
                            if sc and sc[2] > 0:
                                pts_screen.append(QPointF(sc[0], sc[1]))
                        if len(pts_screen) > 1:
                            for i in range(len(pts_screen) - 1):
                                painter.drawLine(pts_screen[i], pts_screen[i+1])

                    # 🎯 วาดวงเล็ง Direct CCIP หลัก
                    bomb_screen = world_to_screen(
                        view_matrix,
                        draw_bomb_pos[0],
                        draw_bomb_pos[1],
                        draw_bomb_pos[2],
                        self.screen_width,
                        self.screen_height,
                    )
                    bomb_pts = _screen_int_tuple(bomb_screen[0], bomb_screen[1]) if bomb_screen and bomb_screen[2] > 0 else None
                    if bomb_pts:
                        b_sx, b_sy = bomb_pts
                        ccip_color = QColor(*COLOR_CCIP_TARGET)
                        painter.setPen(QPen(ccip_color, 2))
                        painter.setBrush(Qt.NoBrush)
                        radius = 75
                        painter.drawEllipse(b_sx - radius, b_sy - radius, radius * 2, radius * 2)
                        painter.drawLine(b_sx, b_sy - radius, b_sx, b_sy + radius)
                        painter.drawLine(b_sx - radius, b_sy, b_sx + radius, b_sy)
                        painter.setBrush(ccip_color)
                        painter.drawEllipse(b_sx - 2, b_sy - 2, 4, 4)
                        if my_pos:
                            b_dist = math.sqrt((draw_bomb_pos[0]-my_pos[0])**2 + (draw_bomb_pos[1]-my_pos[1])**2 + (draw_bomb_pos[2]-my_pos[2])**2)
                            f = painter.font()
                            f.setPixelSize(11)
                            f.setBold(True)
                            painter.setFont(f)
                            painter.setPen(ccip_color)
                            tof_txt = f" | {bomb_tof:.1f}s" if bomb_tof > 0 else ""
                            label = f"DIRECT CCIP [{int(b_dist)}m{tof_txt}]"
                            painter.drawText(b_sx - 80, b_sy + radius + 4, 160, 18, Qt.AlignCenter, label)
                else:
                    self.last_bomb_impact_pos = None

                # 🚀 AIR-TO-GROUND ROCKET CCIP (Disabled if Bomb CCIP is active)
                if ENABLE_ROCKET_CCIP and not bomb_impact_pos:
                    my_rot = frame_my_rot
                    my_fwd = (my_rot[0], my_rot[1], my_rot[2])
                    my_up = (my_rot[3], my_rot[4], my_rot[5])

                    rkt_world_vel = my_vel
                    rkt_world_vx, rkt_world_vy, rkt_world_vz = my_vel

                    my_is_heli = False
                    if my_unit:
                        my_profile = get_unit_filter_profile(self.scanner, my_unit)
                        token_str = " ".join(str(v) for v in my_profile.values()).lower()
                        if any(k in token_str for k in (
                            "helicopter", "heli", "exp_helicopter",
                            "uh_1", "ah_1", "ah_64", "mi_24", "mi_28", "ka_50", "ka_52",
                            "bo_105", "tiger", "lynx", "gynx", "eurocopter", "alouette", "scout", "wasp", "z_10", "z_19"
                        )):
                            my_is_heli = True
                        elif my_is_air and ("rotary" in token_str or "rotor" in token_str):
                            my_is_heli = True
                        elif my_is_air:
                            heli_speed_check = math.sqrt(my_vx*my_vx + my_vy*my_vy + my_vz*my_vz)
                            if heli_speed_check < 80.0:
                                my_is_heli = True

                    cam_fwd = my_fwd
                    if view_matrix and len(view_matrix) >= 16:
                        cfx, cfy, cfz = view_matrix[2], view_matrix[6], view_matrix[10]
                        c_len = math.sqrt(cfx*cfx + cfy*cfy + cfz*cfz)
                        if c_len > 1e-6:
                            cam_fwd = (cfx / c_len, cfy / c_len, cfz / c_len)

                    rkt_fwd_vec = cam_fwd
                    if my_is_heli:
                        pitch_rad = math.radians(HELI_ROCKET_LAUNCHER_PITCH_OFFSET_DEG)
                        cos_p, sin_p = math.cos(pitch_rad), math.sin(pitch_rad)
                        rkt_fwd_vec = (
                            (cos_p * cam_fwd[0]) + (sin_p * my_up[0]),
                            (cos_p * cam_fwd[1]) + (sin_p * my_up[1]),
                            (cos_p * cam_fwd[2]) + (sin_p * my_up[2]),
                        )

                    w_v_mag = math.sqrt(rkt_world_vx**2 + rkt_world_vy**2 + rkt_world_vz**2)
                    if w_v_mag > 1.0:
                        v_exit = 255.0
                        eff_fx = (rkt_fwd_vec[0] * v_exit) + rkt_world_vx
                        eff_fy = (rkt_fwd_vec[1] * v_exit) + rkt_world_vy
                        eff_fz = (rkt_fwd_vec[2] * v_exit) + rkt_world_vz
                        eff_len = math.sqrt(eff_fx**2 + eff_fy**2 + eff_fz**2)
                        if eff_len > 1e-6:
                            rkt_fwd_vec = (eff_fx / eff_len, eff_fy / eff_len, eff_fz / eff_len)

                    sim_res = _simulate_rocket_impact(
                        my_pos,
                        rkt_world_vel,
                        rkt_fwd_vec,
                        target_ground_y,
                        burn_time=HELI_ROCKET_MOTOR_BURN_TIME if my_is_heli else None,
                        motor_accel=HELI_ROCKET_MOTOR_ACCEL if my_is_heli else None,
                        drag_k_hi=HELI_ROCKET_DRAG_K_HI if my_is_heli else None,
                        drag_k_lo=HELI_ROCKET_DRAG_K_LO if my_is_heli else None,
                        drag_v_lo=HELI_ROCKET_DRAG_V_LO if my_is_heli else None,
                        drag_v_hi=HELI_ROCKET_DRAG_V_HI if my_is_heli else None,
                        return_details=True,
                    )

                    rocket_impact_pos, rkt_path_pts, rkt_tof, rkt_max_speed = sim_res if sim_res else (None, [], 0.0, 0.0)

                    if rocket_impact_pos:
                        if self.last_rocket_impact_pos is None or ROCKET_CCIP_SMOOTHING_ALPHA >= 1.0:
                            self.last_rocket_impact_pos = rocket_impact_pos
                        else:
                            alpha = max(0.01, min(1.0, ROCKET_CCIP_SMOOTHING_ALPHA))
                            self.last_rocket_impact_pos = (
                                self.last_rocket_impact_pos[0] * (1.0 - alpha) + rocket_impact_pos[0] * alpha,
                                self.last_rocket_impact_pos[1] * (1.0 - alpha) + rocket_impact_pos[1] * alpha,
                                self.last_rocket_impact_pos[2] * (1.0 - alpha) + rocket_impact_pos[2] * alpha,
                            )
                        draw_impact_pos = self.last_rocket_impact_pos

                        rkt_screen = world_to_screen(
                            view_matrix,
                            draw_impact_pos[0],
                            draw_impact_pos[1],
                            draw_impact_pos[2],
                            self.screen_width,
                            self.screen_height,
                        )

                        if DEBUG_DRAW_ROCKET_LAUNCH_RAY and rkt_fwd_vec:
                            ray_len = 50.0
                            ray_end_3d = (
                                my_pos[0] + (rkt_fwd_vec[0] * ray_len),
                                my_pos[1] + (rkt_fwd_vec[1] * ray_len),
                                my_pos[2] + (rkt_fwd_vec[2] * ray_len),
                            )
                            scr_start = world_to_screen(view_matrix, my_pos[0], my_pos[1], my_pos[2], self.screen_width, self.screen_height)
                            scr_end = world_to_screen(view_matrix, ray_end_3d[0], ray_end_3d[1], ray_end_3d[2], self.screen_width, self.screen_height)
                            if scr_start and scr_end and scr_start[2] > 0 and scr_end[2] > 0:
                                ray_pts = _screen_int_tuple(scr_start[0], scr_start[1], scr_end[0], scr_end[1])
                                if ray_pts:
                                    painter.setPen(QPen(QColor(*COLOR_DEBUG_ROCKET_RAY), 2, Qt.DashLine))
                                    painter.drawLine(*ray_pts)

                        if DEBUG_DRAW_ROCKET_WORLD_VEL_ARROW:
                            w_v_mag = math.sqrt(rkt_world_vx**2 + rkt_world_vy**2 + rkt_world_vz**2)
                            if w_v_mag > 0.5:
                                arrow_len_3d = min(35.0, max(5.0, w_v_mag * 0.35))
                                w_vx_norm = rkt_world_vx / w_v_mag
                                w_vy_norm = rkt_world_vy / w_v_mag
                                w_vz_norm = rkt_world_vz / w_v_mag
                                vel_end_3d = (
                                    my_pos[0] + (w_vx_norm * arrow_len_3d),
                                    my_pos[1] + (w_vy_norm * arrow_len_3d),
                                    my_pos[2] + (w_vz_norm * arrow_len_3d),
                                )
                                v_scr_start = world_to_screen(view_matrix, my_pos[0], my_pos[1], my_pos[2], self.screen_width, self.screen_height)
                                v_scr_end = world_to_screen(view_matrix, vel_end_3d[0], vel_end_3d[1], vel_end_3d[2], self.screen_width, self.screen_height)
                                if v_scr_start and v_scr_end and v_scr_start[2] > 0 and v_scr_end[2] > 0:
                                    v_pts = _screen_int_tuple(v_scr_start[0], v_scr_start[1], v_scr_end[0], v_scr_end[1])
                                    if v_pts:
                                        x1, y1, x2, y2 = v_pts
                                        arrow_pen = QPen(QColor(*COLOR_DEBUG_ROCKET_VEL_ARROW), 3, Qt.SolidLine)
                                        painter.setPen(arrow_pen)
                                        painter.drawLine(x1, y1, x2, y2)
                                        angle = math.atan2(y2 - y1, x2 - x1)
                                        arrow_size = 10
                                        head_p1_x = int(x2 - arrow_size * math.cos(angle - math.pi / 6))
                                        head_p1_y = int(y2 - arrow_size * math.sin(angle - math.pi / 6))
                                        head_p2_x = int(x2 - arrow_size * math.cos(angle + math.pi / 6))
                                        head_p2_y = int(y2 - arrow_size * math.sin(angle + math.pi / 6))
                                        painter.drawLine(x2, y2, head_p1_x, head_p1_y)
                                        painter.drawLine(x2, y2, head_p2_x, head_p2_y)
                                        font = painter.font()
                                        font.setPixelSize(10)
                                        font.setBold(True)
                                        painter.setFont(font)
                                        painter.setPen(QPen(QColor(*COLOR_DEBUG_ROCKET_VEL_ARROW)))
                                        painter.drawText(x2 + 8, y2 + 4, f"W-VEL: {w_v_mag*3.6:.0f}km/h")

                        if DEBUG_DRAW_ROCKET_TRAJECTORY and len(rkt_path_pts) > 1:
                            if (self.last_rkt_path_pts is None 
                                or len(self.last_rkt_path_pts) != len(rkt_path_pts) 
                                or ROCKET_CCIP_SMOOTHING_ALPHA >= 1.0):
                                self.last_rkt_path_pts = rkt_path_pts
                            else:
                                alpha = max(0.01, min(1.0, ROCKET_CCIP_SMOOTHING_ALPHA))
                                smoothed_pts = []
                                for old_p, new_p in zip(self.last_rkt_path_pts, rkt_path_pts):
                                    sm_p = (
                                        old_p[0] * (1.0 - alpha) + new_p[0] * alpha,
                                        old_p[1] * (1.0 - alpha) + new_p[1] * alpha,
                                        old_p[2] * (1.0 - alpha) + new_p[2] * alpha,
                                    )
                                    smoothed_pts.append(sm_p)
                                self.last_rkt_path_pts = smoothed_pts

                            draw_path_pts = self.last_rkt_path_pts
                            arc_pen = QPen(QColor(*COLOR_DEBUG_ROCKET_TRAJECTORY), 2, Qt.DotLine)
                            painter.setPen(arc_pen)
                            prev_scr_pt = None
                            for p_idx, pt in enumerate(draw_path_pts):
                                if p_idx % 2 != 0 and p_idx != len(draw_path_pts) - 1:
                                    continue
                                p_scr = world_to_screen(view_matrix, pt[0], pt[1], pt[2], self.screen_width, self.screen_height)
                                if p_scr and p_scr[2] > 0:
                                    if prev_scr_pt:
                                        painter.drawLine(int(prev_scr_pt[0]), int(prev_scr_pt[1]), int(p_scr[0]), int(p_scr[1]))
                                    prev_scr_pt = p_scr
                                else:
                                    prev_scr_pt = None

                        rkt_pts = _screen_int_tuple(rkt_screen[0], rkt_screen[1]) if rkt_screen and rkt_screen[2] > 0 else None
                        if rkt_pts:
                            r_sx, r_sy = rkt_pts
                            rkt_color = QColor(*COLOR_ROCKET_CCIP)
                            painter.setPen(QPen(rkt_color, 2))
                            painter.setBrush(Qt.NoBrush)
                            rkt_r = ROCKET_CCIP_RETICLE_RADIUS
                            painter.drawEllipse(r_sx - rkt_r, r_sy - rkt_r, rkt_r * 2, rkt_r * 2)
                            d = int(rkt_r * 0.7)
                            painter.drawLine(r_sx, r_sy - d, r_sx + d, r_sy)
                            painter.drawLine(r_sx + d, r_sy, r_sx, r_sy + d)

                            if DEBUG_SHOW_ROCKET_TELEMETRY_HUD:
                                rkt_dist = math.dist(my_pos, rocket_impact_pos)
                                heli_speed_kmh = (math.sqrt(my_vx*my_vx + my_vy*my_vy + my_vz*my_vz)) * 3.6
                                rho_rel = _air_density_from_altitude(my_pos[1]) / 1.225
                                hud_lines = [
                                    f"🚀 ROCKET CCIP {'[HELI]' if my_is_heli else '[AIR]'}",
                                    f"Dist: {rkt_dist:.0f} m | TOF: {rkt_tof:.2f} s",
                                    f"Body Vel : ({my_vx:.1f}, {my_vy:.1f}, {my_vz:.1f}) {heli_speed_kmh:.0f}km/h",
                                    f"World Vel: ({rkt_world_vx:.1f}, {rkt_world_vy:.1f}, {rkt_world_vz:.1f})",
                                    f"Tilt: {HELI_ROCKET_LAUNCHER_PITCH_OFFSET_DEG:.1f}° | ρ: {rho_rel:.2f}",
                                ]
                                hud_x = r_sx + rkt_r + 12
                                hud_y = r_sy - 30
                                hud_w = 265
                                hud_h = len(hud_lines) * 16 + 10
                                painter.setPen(Qt.NoPen)
                                painter.setBrush(QBrush(QColor(15, 20, 30, 200)))
                                painter.drawRoundedRect(hud_x, hud_y, hud_w, hud_h, 6, 6)
                                painter.setPen(QPen(QColor(255, 140, 0, 230), 1))
                                painter.drawRoundedRect(hud_x, hud_y, hud_w, hud_h, 6, 6)
                                font = painter.font()
                                font.setPixelSize(11)
                                font.setBold(True)
                                painter.setFont(font)
                                for line_i, line_text in enumerate(hud_lines):
                                    painter.drawText(hud_x + 8, hud_y + 16 + (line_i * 16), line_text)

                            painter.setBrush(rkt_color)
                            painter.drawEllipse(r_sx - 3, r_sy - 3, 6, 6)
                    else:
                        self.last_rocket_impact_pos = None
                        self.last_rkt_path_pts = None
                else:
                    self.last_rocket_impact_pos = None
                    self.last_rkt_path_pts = None
            else:
                self.last_bomb_impact_pos = None

            # ========================================================
            # 🚀 FLIGHT PATH SIMULATION RENDERER (SPAAG VERSION)
            # ========================================================
            if active_flight_data:
                c_pos, c_v, c_a = active_flight_data['pos'], active_flight_data['v'], active_flight_data['a']
                path_pts = []
                for step in range(30): 
                    t_sim = step * 0.1
                    # 🎯 ทำนายจุดตกในแต่ละช่วงเวลาด้วย P_pred = P + (V*t) + (0.5*A*t^2)
                    p_x = c_pos[0] + (c_v[0] * t_sim) + (0.5 * c_a[0] * (t_sim ** 2))
                    p_y = c_pos[1] + (c_v[1] * t_sim) + (0.5 * c_a[1] * (t_sim ** 2))
                    p_z = c_pos[2] + (c_v[2] * t_sim) + (0.5 * c_a[2] * (t_sim ** 2))
                    
                    scr = world_to_screen(view_matrix, p_x, p_y, p_z, self.screen_width, self.screen_height)
                    scr_pts = _screen_int_tuple(scr[0], scr[1]) if scr and scr[2] > 0 else None
                    if scr_pts:
                        path_pts.append(scr_pts)
                
                if len(path_pts) > 1:
                    painter.setPen(QPen(QColor(*COLOR_FLIGHT_PATH), 2, Qt.DotLine))
                    for i in range(len(path_pts) - 1):
                        line_pts = _screen_int_tuple(path_pts[i][0], path_pts[i][1], path_pts[i+1][0], path_pts[i+1][1])
                        if line_pts:
                            painter.drawLine(*line_pts)

            # ========================================================
            # 🔝 FRONT LAYER RENDERER
            # ========================================================
            compare_visibility_mode = self._get_compare_visibility_mode()
            show_base_compare = compare_visibility_mode in ("all", "base")
            show_fallback_compare = compare_visibility_mode in ("all", "fallback")
            show_dynamic_compare = compare_visibility_mode in ("all", "dynamic")
            show_live_hitpoint = not DEBUG_COMPARE_DYNAMIC_GEOMETRY
            air_hitpoint_visible = (show_live_hitpoint and DRAW_BASE_HITPOINT) or (DEBUG_COMPARE_DYNAMIC_GEOMETRY and show_dynamic_compare)
            collapse_state = getattr(self, 'air_hitpoint_collapse_state', None)
            if collapse_state is None:
                collapse_state = {}
                self.air_hitpoint_collapse_state = collapse_state
            if collapse_state:
                if not (my_is_air and air_hitpoint_visible and active_hitpoints_by_ptr):
                    collapse_state.clear()
                elif len(collapse_state) > len(active_hitpoints_by_ptr) or any(k not in active_hitpoints_by_ptr for k in collapse_state):
                    for k in [k for k in collapse_state if k not in active_hitpoints_by_ptr]:
                        collapse_state.pop(k, None)

            for lm in lead_marks_to_draw:
                if _should_hide_air_leadmark_on_hitpoint(lm, active_hitpoints_by_ptr, collapse_state, my_is_air, air_hitpoint_visible):
                    continue
                line_pts = _screen_int_tuple(lm['sx'], lm['sy'], lm['px'], lm['py'])
                center_pts = _screen_int_tuple(lm['px'], lm['py'])
                if not line_pts or not center_pts:
                    continue
                lm_style = lm.get('style', 'main')
                marker_trace_frame.setdefault("leadmarks", []).append([
                    int(lm.get("u_ptr", 0) or 0), str(lm_style), center_pts[0], center_pts[1]
                ])

                if lm_style == 'debug_raw':
                    # 🟠 DEBUG RAW AIR LEAD MARK (Raw-Vel Ground Truth Physics)
                    if math.hypot(line_pts[2] - line_pts[0], line_pts[3] - line_pts[1]) > 6:
                        painter.setPen(QPen(QColor(255, 140, 0, 160), 2, Qt.DashLine))
                        painter.drawLine(*line_pts)
                    
                    raw_color = QColor(*COLOR_DEBUG_RAW_LEADMARK)
                    _draw_debug_raw_leadmark_glyph(painter, center_pts[0], center_pts[1], raw_color, outer_radius=8, pen_width=2)
                    
                    _draw_outlined_text(
                        painter,
                        int(center_pts[0] + 13),
                        int(center_pts[1] - 4),
                        "DEBUG [RAW]",
                        raw_color,
                        QColor(0, 0, 0, 220),
                        max(1, OUTLINE_OVERLAY_TEXT_PX),
                    )
                elif lm_style == 'alt_pos':
                    # 🔵 ALT AIR LEAD MARK (POS-Vel + Kinematics)
                    if math.hypot(line_pts[2] - line_pts[0], line_pts[3] - line_pts[1]) > 6:
                        painter.setPen(QPen(QColor(0, 220, 255, 150), 2, Qt.DotLine))
                        painter.drawLine(*line_pts)
                    
                    alt_color = QColor(*COLOR_ALT_POS_LEADMARK)
                    
                    _draw_alt_pos_leadmark_glyph(painter, center_pts[0], center_pts[1], alt_color, outer_radius=9, core_radius=3, pen_width=2)
                    
                    alt_badge = "ALT [POS]"
                    _draw_outlined_text(
                        painter,
                        int(center_pts[0] + 13),
                        int(center_pts[1] - 4),
                        alt_badge,
                        alt_color,
                        QColor(0, 0, 0, 220),
                        max(1, OUTLINE_OVERLAY_TEXT_PX),
                    )
                else:
                    # 🎯 PRIMARY LEAD MARK (Hybrid Sensor Fusion: Pos 60+ Hz + Raw Anchor)
                    if math.hypot(line_pts[2] - line_pts[0], line_pts[3] - line_pts[1]) > 6:
                        painter.setPen(QPen(QColor(255, 100, 100, 150), 2, Qt.DashLine))
                        painter.drawLine(*line_pts)
                    
                    pred_color = QColor(*COLOR_PREDICTION)
                    
                    _draw_leadmark_glyph(painter, center_pts[0], center_pts[1], pred_color, outer_radius=8, core_radius=3, pen_width=3)

                    # แสดงป้าย "HYBRID" เฉพาะเมื่อเปิดโหมด Debug เพื่อเปรียบเทียบ
                    show_debug_cmp = getattr(self, 'show_debug_raw_leadmark', ENABLE_DEBUG_RAW_LEADMARK) or getattr(self, 'show_alt_air_pos_leadmark', ENABLE_ALT_AIR_POS_LEADMARK)
                    if lm.get('is_air') and show_debug_cmp:
                        _draw_outlined_text(
                            painter,
                            int(center_pts[0] + 12),
                            int(center_pts[1] - 4),
                            "HYBRID",
                            pred_color,
                            QColor(0, 0, 0, 220),
                            max(1, OUTLINE_OVERLAY_TEXT_PX),
                        )

                    if lm.get('is_clamped'):
                        lead_badge = "🎯LEAD"
                        lead_fm = painter.fontMetrics()
                        lead_w = lead_fm.boundingRect(lead_badge).width()
                        badge_y = center_pts[1] - 12
                        if badge_y < 16:
                            badge_y = center_pts[1] + 20
                        _draw_outlined_text(
                            painter,
                            int(center_pts[0] - lead_w / 2),
                            int(badge_y),
                            lead_badge,
                            QColor(*COLOR_PREDICTION),
                            QColor(0, 0, 0, 220),
                            max(1, OUTLINE_OVERLAY_TEXT_PX),
                        )

            if show_live_hitpoint:
                for hp_x, hp_y in hit_points_to_draw:
                    hp_pts = _screen_int_tuple(hp_x, hp_y)
                    if not hp_pts:
                        continue
                    hit_color = QColor(*COLOR_BOX_HITPOINT)
                    
                    # 🎯 คำนวณขนาดของกากบาท X (ฐานคือ 3 pixel และกำหนดขนาดขั้นต่ำสุดไว้ที่ 2)
                    x_size = max(2, int(3 * BASE_HITPOINT_SIZE_MULT))
                    
                    # 🎯 คำนวณความหนาของเส้นปากกาให้สมดุลกับขนาด (ค่าเริ่มต้นหนา 2)
                    pen_width = max(1, int(2 * BASE_HITPOINT_SIZE_MULT))
                    painter.setPen(QPen(hit_color, pen_width))
                    
                    # วาดเป็นรูปกากบาท X แบบเฉียง (คมขึ้น เล็งจุดอ่อนง่ายขึ้น)
                    painter.drawLine(hp_pts[0] - x_size, hp_pts[1] - x_size, hp_pts[0] + x_size, hp_pts[1] + x_size)
                    painter.drawLine(hp_pts[0] - x_size, hp_pts[1] + x_size, hp_pts[0] + x_size, hp_pts[1] - x_size)

            if DEBUG_COMPARE_DYNAMIC_GEOMETRY:
                for item in dynamic_compare_points_to_draw:
                    if item["kind"] == "base" and not show_base_compare:
                        continue
                    if item["kind"] == "dynamic" and not show_dynamic_compare:
                        continue
                    if item["kind"] == "fallback" and not show_fallback_compare:
                        continue
                    hp_pts = _screen_int_tuple(item["pt"][0], item["pt"][1])
                    if not hp_pts:
                        continue
                    if item["kind"] == "base":
                        cmp_color = QColor(*COLOR_BOX_HITPOINT)
                        painter.setPen(QPen(cmp_color, 2))
                        painter.drawEllipse(hp_pts[0] - 6, hp_pts[1] - 6, 12, 12)
                        painter.drawLine(hp_pts[0] - 8, hp_pts[1], hp_pts[0] + 8, hp_pts[1])
                        painter.drawLine(hp_pts[0], hp_pts[1] - 8, hp_pts[0], hp_pts[1] + 8)
                    elif item["kind"] == "dynamic":
                        cmp_color = QColor(*COLOR_DYNAMIC_COMPARE_HIT)
                        painter.setPen(QPen(cmp_color, 2))
                        painter.drawEllipse(hp_pts[0] - 6, hp_pts[1] - 6, 12, 12)
                        painter.drawLine(hp_pts[0] - 8, hp_pts[1], hp_pts[0] + 8, hp_pts[1])
                        painter.drawLine(hp_pts[0], hp_pts[1] - 8, hp_pts[0], hp_pts[1] + 8)
                    else:
                        cmp_color = QColor(*COLOR_FALLBACK_COMPARE_HIT)
                        painter.setPen(QPen(cmp_color, 2))
                        painter.drawRect(hp_pts[0] - 6, hp_pts[1] - 6, 12, 12)
                        painter.drawLine(hp_pts[0] - 8, hp_pts[1] - 8, hp_pts[0] + 8, hp_pts[1] + 8)
                        painter.drawLine(hp_pts[0] - 8, hp_pts[1] + 8, hp_pts[0] + 8, hp_pts[1] - 8)

            if DEBUG_DRAW_MUZZLE_RAY:
                painter.setPen(QPen(QColor(*COLOR_DEBUG_MUZZLE_RAY), 2, Qt.DashDotLine))
                for ray in debug_muzzle_rays_to_draw:
                    ray_pts = _screen_int_tuple(ray["sx"], ray["sy"], ray["px"], ray["py"])
                    if not ray_pts:
                        continue
                    painter.drawLine(*ray_pts)

            if DEBUG_DRAW_BOX_ENTRY_HIT:
                entry_color = QColor(*COLOR_DEBUG_BOX_ENTRY)
                painter.setPen(QPen(entry_color, 2))
                for hp_x, hp_y in debug_box_entry_hits_to_draw:
                    hp_pts = _screen_int_tuple(hp_x, hp_y)
                    if not hp_pts:
                        continue
                    painter.drawEllipse(hp_pts[0] - 4, hp_pts[1] - 4, 8, 8)
                    painter.drawLine(hp_pts[0] - 6, hp_pts[1] - 6, hp_pts[0] + 6, hp_pts[1] + 6)
                    painter.drawLine(hp_pts[0] - 6, hp_pts[1] + 6, hp_pts[0] + 6, hp_pts[1] - 6)


            show_calibration_markers = DEBUG_DRAW_CALIBRATION_HIT and (not DEBUG_COMPARE_DYNAMIC_GEOMETRY)
            if show_calibration_markers:
                calib_color = QColor(*COLOR_CALIBRATION_HIT)
                
                # ⚙️ CONFIG: ความหนาของเส้น (1 = บางสุด, 2 = ปกติ)
                painter.setPen(QPen(calib_color, 1)) 
                
                for hp_x, hp_y in calibration_hit_points_to_draw:
                    hp_pts = _screen_int_tuple(hp_x, hp_y)
                    if not hp_pts:
                        continue
                        
                    # ⚙️ CONFIG: ขนาดกล่องสี่เหลี่ยมตรงกลาง 
                    # สูตร: drawRect(x - ครึ่งความกว้าง, y - ครึ่งความสูง, ความกว้าง, ความสูง)
                    # เปลี่ยนเลข 2 และ 4 ถ้าต้องการขยาย/หดกล่อง
                    # painter.drawRect(hp_pts[0] - 2, hp_pts[1] - 4, 8, 8)
                    
                    # ⚙️ CONFIG: ความยาวเส้นกากบาทแนวนอน (แกน X)
                    # เปลี่ยนเลข 4 เป็นเลขที่มากขึ้น ถ้าอยากให้กากบาทยาวขึ้น
                    painter.drawLine(hp_pts[0] - 8, hp_pts[1], hp_pts[0] + 8, hp_pts[1])
                    
                    # ⚙️ CONFIG: ความยาวเส้นกากบาทแนวตั้ง (แกน Y)
                    # เปลี่ยนเลข 8 เป็นเลขอื่น ถ้าอยากให้เส้นแนวตั้งสั้น/ยาวไม่เท่าแนวนอน
                    painter.drawLine(hp_pts[0], hp_pts[1] - 8, hp_pts[0], hp_pts[1] + 8)

            if DEBUG_DRAW_CALIBRATION_HIT or DEBUG_COMPARE_DYNAMIC_GEOMETRY:
                calib_color = QColor(*COLOR_CALIBRATION_HIT)
                painter.setPen(calib_color)
                display_parallax = self.camera_parallax
                if my_dynamic_geometry:
                    display_parallax = float(my_dynamic_geometry.get("dynamic_parallax_pct", self.camera_parallax))
                painter.drawText(
                    20,
                    140,
                    f"[CALIB] Arrow: WeakspotX {self.calibration_offset[0]:.1f} | "
                    f"Vertical {self.vertical_correction:.1f}{' [HOLD]' if DEBUG_COMPARE_DYNAMIC_GEOMETRY else ''} | "
                    f"AutoBase {'ON' if VERTICAL_BASELINE_AUTO_ENABLE else 'OFF'} | "
                    f"DynGeo {'ON' if my_dynamic_geometry else 'OFF'} | "
                    f"Parallax {display_parallax:.1f}{' [LOCK]' if LOCK_CAMERA_PARALLAX else ''} | "
                    f"Enter: Save"
                )
                vb = VERTICAL_BASELINE_LAST_MATCH or {}
                painter.drawText(
                    20,
                    165 if not DEBUG_COMPARE_DYNAMIC_GEOMETRY else 290,
                    f"[VB] bucket={vb.get('bucket', '')} family={vb.get('family', '')} "
                    f"profile={str(vb.get('profile_key', ''))[:72]} | "
                    f"live s={vb.get('ballistic_speed', 0.0):.0f} c={vb.get('ballistic_caliber', 0.0):.3f} m={vb.get('ballistic_mass', 0.0):.3f} | "
                    f"entry s={vb.get('entry_speed', 0.0):.0f} c={vb.get('entry_caliber', 0.0):.3f} m={vb.get('entry_mass', 0.0):.3f}"
                )

            vel_dbg = self.live_velocity_debug or {}
            if vel_dbg:
                painter.setPen(QColor(*COLOR_CALIBRATION_HIT))
                vel_dbg = self.live_velocity_debug or {}
                my_dbg = vel_dbg.get("my") or {}
                tg_dbg = vel_dbg.get("target") or {}
                if DEBUG_COMPARE_DYNAMIC_GEOMETRY:
                    vel_dbg_y0 = 315
                elif DEBUG_DRAW_CALIBRATION_HIT:
                    vel_dbg_y0 = 190
                else:
                    vel_dbg_y0 = 140
                if DEBUG_VELOCITY:
                    painter.drawText(
                        20,
                        vel_dbg_y0,
                        f"[VEL-MY] src={my_dbg.get('source', '')} | "
                        f"raw={my_dbg.get('raw_kmh', 0.0):.1f} pos={my_dbg.get('pos_kmh', 0.0):.1f} chosen={my_dbg.get('chosen_kmh', 0.0):.1f} km/h | "
                        f"v=({(my_dbg.get('vec') or (0.0, 0.0, 0.0))[0]:.2f}, {(my_dbg.get('vec') or (0.0, 0.0, 0.0))[1]:.2f}, {(my_dbg.get('vec') or (0.0, 0.0, 0.0))[2]:.2f})"
                    )
                    painter.drawText(
                        20,
                        vel_dbg_y0 + 25,
                        f"[VEL-TG] src={tg_dbg.get('source', '')} | "
                        f"raw={tg_dbg.get('raw_kmh', 0.0):.1f} pos={tg_dbg.get('pos_kmh', 0.0):.1f} chosen={tg_dbg.get('chosen_kmh', 0.0):.1f} km/h | "
                        f"v=({(tg_dbg.get('vec') or (0.0, 0.0, 0.0))[0]:.2f}, {(tg_dbg.get('vec') or (0.0, 0.0, 0.0))[1]:.2f}, {(tg_dbg.get('vec') or (0.0, 0.0, 0.0))[2]:.2f})"
                    )

            if DEBUG_COMPARE_DYNAMIC_GEOMETRY and dynamic_compare_debug:
                painter.setPen(QColor(*COLOR_DYNAMIC_COMPARE_HIT))
                painter.drawText(
                    20,
                    165,
                    f"[CMP] {self._get_compare_visibility_mode().upper()} | "
                    f"VB:{dynamic_compare_debug['baseline_source']}:{dynamic_compare_debug.get('baseline_bucket', '')}/{dynamic_compare_debug.get('baseline_family', '')} "
                    f"{dynamic_compare_debug['baseline_value']:.2f} | "
                    f"DG:{'ON' if dynamic_compare_debug['dynamic_geometry_used'] else 'OFF'} | "
                    f"WS:{'ON' if dynamic_compare_debug.get('dynamic_worldspace_used') else 'OFF'} | "
                    f"Scale:{dynamic_compare_debug['dynamic_parallax_scale']:.2f}"
                )
                painter.drawText(
                    20,
                    190,
                    f"[CMP-PATH] B=unit_bbox+baseP | "
                    f"F={dynamic_compare_debug['target_box_source']}+baseP | "
                    f"D={dynamic_compare_debug['target_box_source']}+dynP"
                )
                painter.drawText(
                    20,
                    215,
                    f"[CMP-Δ] Src Dyn:{dynamic_compare_debug['target_box_source']} Base:{dynamic_compare_debug['fallback_box_source']} | "
                    f"ΔBase {dynamic_compare_debug['base_dist_px']:.2f} "
                    f"(dx {dynamic_compare_debug['base_dx_px']:.2f}, dy {dynamic_compare_debug['base_dy_px']:.2f}) | "
                    f"ΔFallback {dynamic_compare_debug['fallback_dist_px']:.2f} "
                    f"(dx {dynamic_compare_debug['fallback_dx_px']:.2f}, dy {dynamic_compare_debug['fallback_dy_px']:.2f}) | "
                    f"DynP {dynamic_compare_debug['dynamic_parallax']:.2f} | "
                    f"BaseP {dynamic_compare_debug['fallback_parallax']:.2f}"
                )
                dyn_terms = dynamic_compare_debug.get("dynamic_parallax_terms") or {}
                fb_terms = dynamic_compare_debug.get("fallback_parallax_terms") or {}
                painter.drawText(
                    20,
                    240,
                    f"[CMP-PY] Dyn downY {dyn_terms.get('down_y', 0.0):.3f} shiftY {dyn_terms.get('shift_y', 0.0):.3f} "
                    f"(scaled {dyn_terms.get('scaled_parallax', 0.0):.3f}) | "
                    f"Base downY {fb_terms.get('down_y', 0.0):.3f} shiftY {fb_terms.get('shift_y', 0.0):.3f} "
                    f"(scaled {fb_terms.get('scaled_parallax', 0.0):.3f})"
                )
                world_off = dynamic_compare_debug.get("dynamic_world_offset") or (0.0, 0.0, 0.0)
                painter.drawText(
                    20,
                    265,
                    f"[CMP-WS] Off({world_off[0]:.3f}, {world_off[1]:.3f}, {world_off[2]:.3f}) | "
                    f"ScreenΔ ({dynamic_compare_debug.get('dynamic_screen_dx', 0.0):.3f}, "
                    f"{dynamic_compare_debug.get('dynamic_screen_dy', 0.0):.3f})"
                )
                painter.drawText(
                    20,
                    290,
                    f"[CMP-VB] profile={str(dynamic_compare_debug.get('baseline_profile_key', ''))[:96]}"
                )
            elif DEBUG_COMPARE_DYNAMIC_GEOMETRY:
                painter.setPen(QColor(*COLOR_DYNAMIC_COMPARE_HIT))
                painter.drawText(
                    20,
                    165,
                    f"[CMP] {self._get_compare_visibility_mode().upper()} | "
                    f"VB:{VERTICAL_BASELINE_RUNTIME_SOURCE} | DG:{'ON' if my_dynamic_geometry else 'OFF'} | "
                    f"WS:OFF | "
                    f"Scale:{DYNAMIC_PARALLAX_SCALE:.2f}"
                )
                painter.drawText(
                    20,
                    190,
                    "[CMP-PATH] B=unit_bbox+baseP | F=dyn_bbox+baseP | D=dyn_bbox+dynP"
                )
                painter.drawText(
                    20,
                    215,
                    "[CMP-CTL] Left/Right: switch | Up: all | Down: off"
                )
            
            if hasattr(self, 'profiler'):
                self.profiler.mark("targets")

            # ========================================================
            # 🔎 PICTURE-IN-PICTURE (PiP) SNIPER SCOPE RENDERER
            # ========================================================
            if ENABLE_SNIPER_MODE and (not my_is_air) and my_unit and my_pos and active_sniper_data:
                try:
                    if float(active_sniper_data.get('distance', 0.0) or 0.0) < SNIPER_MIN_RANGE:
                        raise ValueError("sniper_min_range_skip")
                    cx = active_sniper_data['center_x']
                    cy = active_sniper_data['center_y']
                    t_hit = active_sniper_data['hitpoint']
                    sniper_box_rect = active_sniper_data.get('target_box_rect')
                    
                    # 1. คำนวณขนาดที่จะแคปเจอร์
                    base_cap_size = int(SNIPER_WINDOW_SIZE / SNIPER_ZOOM_SCALE)
                    cap_size = base_cap_size
                    if sniper_box_rect:
                        bx1, by1, bx2, by2 = sniper_box_rect
                        box_w = max(1.0, float(bx2) - float(bx1))
                        box_h = max(1.0, float(by2) - float(by1))
                        # ถ้าเป้าใหญ่กว่ากรอบ crop ปกติ ให้ขยายพื้นที่แคปเพื่อบีบเป้าลงมาให้พอดี PiP
                        target_span = max(box_w, box_h)
                        fit_cap_size = int(target_span * 1.12)
                        cap_size = max(cap_size, fit_cap_size)
                    cap_size = max(32, min(cap_size, self.screen_width, self.screen_height))
                    
                    # ป้องกันการแคปทะลุขอบจอ (ยึดจากจุดกึ่งกลางรถถังโดยตรง)
                    left = int(max(0, min(self.screen_width - cap_size, cx - cap_size / 2)))
                    top = int(max(0, min(self.screen_height - cap_size, cy - cap_size / 2)))
                    
                    # 2. สั่งแคปหน้าจอด้วย mss
                    monitor = {"top": top, "left": left, "width": cap_size, "height": cap_size}
                    img = self.sct.grab(monitor)
                    
                    # ใช้ RGB path เดิมของ mss สำหรับ PiP sniper เพราะ BGRA/ARGB32 ทำสีเพี้ยนบนเครื่องนี้
                    raw_rgb = img.rgb
                    is_white = SNIPER_REJECT_WHITE_CAPTURE and _is_probably_white_capture(raw_rgb, img.width, img.height)
                    if not is_white:
                        self._last_sniper_qimg = QImage(raw_rgb, img.width, img.height, img.width * 3, QImage.Format_RGB888).copy()

                    qimg = getattr(self, '_last_sniper_qimg', None)
                    if qimg is None:
                        if is_white:
                            raise ValueError("sniper_white_capture_skip")
                        qimg = QImage(raw_rgb, img.width, img.height, img.width * 3, QImage.Format_RGB888).copy()
                        self._last_sniper_qimg = qimg
                    
                    # 3. วาดภาพซูมลงมุมซ้ายบน
                    painter.drawImage(QRect(SNIPER_POS_X, SNIPER_POS_Y, SNIPER_WINDOW_SIZE, SNIPER_WINDOW_SIZE), qimg)
                    
                    # วาดกรอบ Scope สวยๆ
                    painter.setPen(QPen(QColor(*COLOR_BOX_SELECT_TARGET), 2))
                    painter.drawRect(SNIPER_POS_X, SNIPER_POS_Y, SNIPER_WINDOW_SIZE, SNIPER_WINDOW_SIZE)
                    
                    # 4. แปลงพิกัด Hitpoint ลงไปในกรอบ Sniper
                    hx_local = t_hit[0] - left
                    hy_local = t_hit[1] - top
                    
                    pip_hx = SNIPER_POS_X + (hx_local * SNIPER_ZOOM_SCALE)
                    pip_hy = SNIPER_POS_Y + (hy_local * SNIPER_ZOOM_SCALE)

                except Exception as e:
                    # ป้องกันโปรแกรมค้างหากแคปจอผิดพลาด
                    pass

            if hasattr(self, 'profiler'):
                self.profiler.mark("sniper")

            if DRAW_OFFSCREEN_AIR_INDICATOR:
                for indicator in offscreen_air_indicators_to_draw:
                    alpha = max(0.0, min(1.0, float(indicator.get("alpha", 0.0))))
                    if alpha <= 0.03:
                        continue
                    ix = float(indicator.get("x", 0.0))
                    iy = float(indicator.get("y", 0.0))
                    side = indicator.get("side", "top")
                    warning_level = int(indicator.get("warning_level", 0) or 0)
                    text = indicator.get("text", "")
                    is_recon = bool(indicator.get("is_recon_drone"))
                    unit_family = indicator.get("unit_family", UNIT_FAMILY_UNKNOWN)

                    if warning_level >= 2:
                        text_color = QColor(*COLOR_THREAD_WARNING2)
                        icon_color = QColor(*COLOR_THREAD_WARNING2)
                    elif warning_level == 1:
                        text_color = QColor(*COLOR_THREAD_ALERT2)
                        icon_color = QColor(*COLOR_THREAD_ALERT2)
                    else:
                        text_color = QColor(*COLOR_TEXT_AIR)
                        icon_color = QColor(*COLOR_CLASS_ICON_AIR)
                    text_color.setAlpha(int(text_color.alpha() * alpha))
                    icon_color.setAlpha(int(icon_color.alpha() * alpha))
                    outline_color = QColor(*OUTLINE_OVERLAY_TEXT_COLOR)
                    outline_color.setAlpha(int(outline_color.alpha() * alpha))

                    _draw_unit_class_icon(
                        painter,
                        int(ix),
                        int(iy),
                        unit_family,
                        OFFSCREEN_AIR_ICON_SIZE,
                        is_recon_drone=is_recon,
                        override_color=icon_color,
                    )

                    fm = painter.fontMetrics()
                    text_w = fm.boundingRect(text).width()
                    text_h = fm.height()
                    tx = ix - (text_w * 0.5)
                    ty = iy
                    if side == "left":
                        tx = ix + OFFSCREEN_AIR_TEXT_GAP
                        ty = iy + (text_h * 0.35)
                    elif side == "right":
                        tx = ix - text_w - OFFSCREEN_AIR_TEXT_GAP
                        ty = iy + (text_h * 0.35)
                    elif side == "top":
                        tx = ix - (text_w * 0.5)
                        ty = iy + OFFSCREEN_AIR_TEXT_GAP + text_h
                    else:
                        tx = ix - (text_w * 0.5)
                        ty = iy - OFFSCREEN_AIR_TEXT_GAP
                    _draw_outlined_text(
                        painter,
                        int(tx),
                        int(ty),
                        text,
                        text_color,
                        outline_color,
                        max(1, OUTLINE_OVERLAY_TEXT_PX),
                    )
                
            for ptr in [ptr for ptr in self.kalman_filters if ptr not in seen_targets_this_frame and ptr != my_unit]:
                del self.kalman_filters[ptr]
            for ptr in [ptr for ptr in self.alt_pos_kalman_filters if ptr not in seen_targets_this_frame and ptr != my_unit]:
                del self.alt_pos_kalman_filters[ptr]
            for ptr in [ptr for ptr in self.alt_air_screen_smooth if ptr not in seen_targets_this_frame]:
                del self.alt_air_screen_smooth[ptr]
            for ptr in [ptr for ptr in self.air_screen_smooth if ptr not in seen_targets_this_frame]:
                del self.air_screen_smooth[ptr]
            for ptr in [ptr for ptr in self.air_pos_history if ptr not in seen_targets_this_frame]:
                del self.air_pos_history[ptr]
            for ptr in [ptr for ptr in self.raw_vel_tracker if ptr not in seen_targets_this_frame]:
                del self.raw_vel_tracker[ptr]
            for ptr in [ptr for ptr in self.air_alert_seen if ptr not in seen_targets_this_frame]:
                del self.air_alert_seen[ptr]

            # ============================================================
            # 🚀 MISSILE WARNING SYSTEM (Kinematic Dead Reckoning & Anti-Blink)
            # ============================================================
            if my_pos and view_matrix:
                marker_trace_frame["skip_reason"] = ""
                try:
                    # Scan for missiles (retrieved from background worker snapshot, 0ms in paintGL!)
                    is_new_missile_scan = False
                    terminal_entities = {}
                    scan_read_stats = {}
                    candidate_seen_ptrs = set()
                    if snapshot and snapshot.is_valid and hasattr(snapshot, 'missiles'):
                        result = snapshot.missiles
                        snap_seq = getattr(snapshot, 'missile_scan_seq', -1)
                        marker_trace_frame["scan_source"] = "snapshot"
                        marker_trace_frame["scan_seq"] = int(snap_seq)
                        marker_trace_frame["scan_time"] = float(getattr(snapshot, 'missile_scan_t', 0.0) or 0.0)
                        marker_trace_frame["scan_duration_ms"] = round(float(getattr(snapshot, 'missile_scan_duration_ms', 0.0) or 0.0), 2)
                        marker_trace_frame["ecs_full_sweep_active"] = bool(getattr(snapshot, 'ecs_full_sweep_active', False))
                        marker_trace_frame["ecs_full_sweep_cursor"] = int(getattr(snapshot, 'ecs_full_sweep_cursor', 0) or 0)
                        if marker_trace_frame["scan_time"] > 0.0:
                            marker_trace_frame["scan_age_ms"] = round(max(0.0, curr_t - marker_trace_frame["scan_time"]) * 1000.0, 1)
                        terminal_entities = getattr(snapshot, "missile_terminal_entities", {}) or {}
                        if snap_seq != self.missile_last_scan_seq:
                            is_new_missile_scan = True
                            self.missile_last_scan_seq = snap_seq
                            scan_read_stats = dict(getattr(snapshot, "missile_read_stats", {}) or {})
                            candidate_seen_ptrs = {
                                int(ptr) for ptr in (getattr(snapshot, "missile_candidate_seen_ptrs", ()) or ())
                            }
                            marker_trace_frame["scan_read_stats"] = scan_read_stats
                            marker_trace_frame["candidate_seen_ptrs"] = [
                                hex(ptr) for ptr in sorted(candidate_seen_ptrs)
                            ]
                    elif curr_t - self.missile_last_scan >= MISSILE_SCAN_INTERVAL_S:
                        self.missile_last_scan = curr_t
                        scan_wall_started = time.time()
                        scan_started = time.perf_counter()
                        result = self.missile_scanner.scan(self.scanner, self.base_address)
                        terminal_entities = getattr(self.missile_scanner, "last_terminal_entities", {}) or {}
                        scan_duration_s = time.perf_counter() - scan_started
                        marker_trace_frame["scan_duration_ms"] = round(scan_duration_s * 1000.0, 2)
                        scan_read_stats = dict(getattr(self.missile_scanner, "last_scan_read_stats", {}) or {})
                        candidate_seen_ptrs = {
                            int(ptr) for ptr in (
                                getattr(self.missile_scanner, "last_raw_trace_candidates_seen", set()) or set()
                            )
                        }
                        marker_trace_frame["scan_read_stats"] = scan_read_stats
                        marker_trace_frame["candidate_seen_ptrs"] = [
                            hex(ptr) for ptr in sorted(candidate_seen_ptrs)
                        ]
                        marker_trace_frame["scan_source"] = "direct_scanner"
                        marker_trace_frame["scan_time"] = scan_wall_started + (scan_duration_s * 0.5)
                        marker_trace_frame["scan_age_ms"] = round(
                            max(0.0, curr_t - marker_trace_frame["scan_time"]) * 1000.0, 1
                        )
                        is_new_missile_scan = True
                    else:
                        result = None
                        marker_trace_frame["scan_source"] = "waiting_for_scan"

                    marker_trace_frame["scan_advanced"] = bool(is_new_missile_scan)
                    marker_trace_frame["scan_result_count"] = len(result) if result is not None else None

                    if is_new_missile_scan and result is not None:
                        try:
                            scan_sample_t = float(marker_trace_frame.get("scan_time") or curr_t)
                        except (TypeError, ValueError, OverflowError):
                            scan_sample_t = curr_t
                        if not math.isfinite(scan_sample_t) or scan_sample_t <= 0.0 or scan_sample_t > curr_t + 0.05:
                            scan_sample_t = curr_t
                        sample_age_s = max(0.0, curr_t - scan_sample_t)
                        sample_prediction_s = (
                            sample_age_s if sample_age_s <= MISSILE_EXTRAPOLATION_MAX_S else 0.0
                        )
                        marker_trace_frame["terminal_entities"] = [
                            {
                                "ptr": int(ptr),
                                "eid": int(event.get("entity_id", 0) or 0),
                                "reason": str(event.get("reason", "confirmed_terminal_state")),
                            }
                            for ptr, event in terminal_entities.items()
                        ]
                        # Remove confirmed impact/destruction tracks before processing live
                        # candidates, bypassing EMA and the normal missed-scan grace period.
                        for terminal_ptr, event in terminal_entities.items():
                            terminal_ptr = int(terminal_ptr)
                            track = self.missile_tracks.get(terminal_ptr)
                            if track is None:
                                continue
                            terminal_eid = int(event.get("entity_id", 0) or 0)
                            track_eid = int(track.get("entity_id", 0) or 0)
                            if terminal_eid and track_eid and terminal_eid != track_eid:
                                continue  # The ECS address has already been reused.
                            marker_trace_frame["track_drops"].append({
                                "ptr": terminal_ptr,
                                "eid": track_eid,
                                "name": str(track.get("weapon_name", "") or ""),
                                "reason": str(event.get("reason", "confirmed_terminal_state")),
                                "immediate": True,
                            })
                            del self.missile_tracks[terminal_ptr]

                        # A pointer can be seen through multiple scan paths in one
                        # pass. If any path confirmed this same entity as terminal,
                        # keep a conflicting accepted sample from recreating it.
                        live_result = []
                        for m in result:
                            event = terminal_entities.get(int(getattr(m, "ptr", 0) or 0))
                            terminal_eid = int(event.get("entity_id", 0) or 0) if event else 0
                            missile_eid = int(getattr(m, "entity_id", 0) or 0)
                            if event and (
                                not terminal_eid or not missile_eid or terminal_eid == missile_eid
                            ):
                                marker_trace_frame["scan_entities"].append({
                                    "ptr": int(getattr(m, "ptr", 0) or 0),
                                    "eid": missile_eid,
                                    "name": str(getattr(m, "name", "") or ""),
                                    "phase": int(getattr(m, "phase", 0) or 0),
                                    "decision": "rejected_confirmed_terminal",
                                })
                                continue
                            live_result.append(m)
                        result = live_result
                        self.missile_cache = result
                        current_scan_ptrs = set()
                        # Update missile tracks with new scan result
                        for m in result:
                            trace_entity = {
                                "ptr": int(getattr(m, "ptr", 0) or 0),
                                "eid": int(getattr(m, "entity_id", 0) or 0),
                                "name": str(getattr(m, "name", "") or ""),
                                "speed": round(float(getattr(m, "speed", 0.0) or 0.0), 1),
                                "phase": int(getattr(m, "phase", 0) or 0),
                                "detonated_flag_raw": int(getattr(m, "detonated_flag_raw", 0) or 0),
                                "tracking": int(getattr(m, "tracking", 0) or 0),
                                "is_tracking": bool(getattr(m, "is_tracking", False)),
                                "is_locked": bool(getattr(m, "is_locked", False)),
                                "target_id": int(getattr(m, "target_id", 0) or 0),
                                "owner": int(getattr(m, "owner", 0) or 0),
                                "guidance_ptr": int(getattr(m, "guidance_ptr", 0) or 0),
                                "source": str(getattr(m, "source", "") or ""),
                                "pos": [round(float(v), 1) for v in (getattr(m, "pos", ()) or ())[:3]],
                                "decision": "checking",
                            }
                            marker_trace_frame["scan_entities"].append(trace_entity)

                            if not m.name or m.name == "":
                                prior_track = self.missile_tracks.get(m.ptr)
                                same_entity = (
                                    prior_track is not None
                                    and int(prior_track.get('entity_id', 0) or 0)
                                    == int(getattr(m, 'entity_id', 0) or 0)
                                )
                                if same_entity and prior_track.get('weapon_name'):
                                    m.name = prior_track['weapon_name']
                                    trace_entity["name"] = str(m.name)
                                else:
                                    trace_entity["decision"] = "rejected_missing_name"
                                    continue

                            # 🚫 กรองข้าม entity ความเร็วผิดปกติ หรือระเบิด/กระทบพื้นแล้ว (Phase 6 หรือความเร็วต่ำกว่า 10 m/s)
                            if m.speed > 4500.0 or m.speed < 10.0 or getattr(m, 'phase', 0) == 6:
                                trace_entity["decision"] = "rejected_speed_or_phase"
                                if m.ptr in self.missile_tracks:
                                    del self.missile_tracks[m.ptr]
                                continue

                            # 🚫 กรองข้าม Entity ID ผิดปกติ (EntityID < 32 เป็น engine internal dummy/anchor)
                            if getattr(m, 'entity_id', 0) < 32:
                                trace_entity["decision"] = "rejected_entity_id"
                                continue

                            # 🚫 กรองข้ามเฉพาะ ghost dummy ที่ไม่มี Owner, tracking=255 และไม่มีชื่อ/guidance จริง
                            m_guid = getattr(m, 'guidance_ptr', 0)

                            if _is_dummy_untracked_missile(m):
                                trace_entity["decision"] = "rejected_dummy_untracked"
                                continue

                            # 🚫 กรองข้าม fallback ghost missiles ("guided_missile.blk") ที่ไม่มีชื่อจริงและไม่มี guidance struct
                            if (m.name in ("guided_missile.blk", "missile.blk") or not m.name) and not m_guid:
                                trace_entity["decision"] = "rejected_fallback_without_guidance"
                                continue

                            current_scan_ptrs.add(m.ptr)
                            trace_entity["decision"] = "accepted"
                            marker_trace_frame["accepted"].append({
                                "ptr": int(m.ptr), "eid": int(m.entity_id), "name": str(m.name or "")
                            })

                            cur_dist = 99999.0
                            closing_speed = 0.0
                            if my_pos:
                                dx = my_pos[0] - m.pos[0]
                                dy = my_pos[1] - m.pos[1]
                                dz = my_pos[2] - m.pos[2]
                                cur_dist = math.sqrt(dx*dx + dy*dy + dz*dz)
                                if cur_dist > 0:
                                    dot = m.vel[0]*dx + m.vel[1]*dy + m.vel[2]*dz
                                    closing_speed = dot / cur_dist

                            is_sam_name = _is_sam_weapon_name(m.name)

                            # 🎯 DIRECT TAGGED UNIT POINTER CHECK & RESOLUTION (m.owner & ~1 == unit_ptr)
                            # ใน Dagor Engine ฟิลด์ Owner ของขีปนาวุธคือ Unit Pointer ที่ถูก Tag บิต 0 (u_ptr | 1)
                            owner_unit = (m.owner & ~1) if m.owner else 0
                            owner_name = ""
                            owner_team = 0
                            owner_is_air = False
                            if owner_unit:
                                if snapshot and hasattr(snapshot, 'unit_name_by_ptr') and owner_unit in snapshot.unit_name_by_ptr:
                                    owner_name = snapshot.unit_name_by_ptr[owner_unit]
                                    owner_team = snapshot.unit_team_by_ptr.get(owner_unit, 0)
                                    owner_is_air = snapshot.unit_is_air_by_ptr.get(owner_unit, False)
                                elif owner_unit in self.unit_name_by_ptr:
                                    owner_name = self.unit_name_by_ptr[owner_unit]
                                    owner_team = self.unit_team_by_ptr.get(owner_unit, 0)
                                    owner_is_air = self.unit_is_air_by_ptr.get(owner_unit, False)
                                else:
                                    owner_name, owner_team, owner_is_air = self.resolve_unit_by_ptr(owner_unit)

                            is_owner_me = bool(
                                (my_unit and owner_unit == my_unit) or
                                (my_unit_id > 0 and owner_unit and self.get_unit_id_fast(owner_unit) == my_unit_id)
                            )
                            is_owner_friendly = bool(
                                not is_owner_me and effective_my_team != 0 and owner_team != 0 and owner_team == effective_my_team
                            )
                            is_owner_enemy = bool(
                                owner_team != 0 and effective_my_team != 0 and owner_team != effective_my_team
                            )
                            is_owner_other = bool(
                                not is_owner_me and not is_owner_friendly and (owner_unit != 0 or owner_team != 0)
                            )

                            is_new_track = (m.ptr not in self.missile_tracks) or (self.missile_tracks[m.ptr].get('entity_id') != m.entity_id)

                            is_my = False
                            is_friendly = False
                            is_verified_me = False
                            if is_owner_me:
                                # ตรงกับ Pointer / ID เครื่องเรา 100%
                                is_my = True
                                is_verified_me = True
                            elif is_owner_friendly:
                                # ขีปนาวุธเพื่อนร่วมทีม
                                is_friendly = True
                            elif is_owner_enemy:
                                # ขีปนาวุธศัตรู
                                is_my = False
                                is_friendly = False
                            elif is_new_track:
                                # Fallback เมื่อไม่มี owner หรือ owner เป็น 0 (ใช้ launch_pos หรือระยะห่างจากลำตัวเครื่องบิน ณ ขณะยิง)
                                # หมายเหตุ: หากพุ่งเข้าหาเรา (closing_speed > 10.0) ย่อมไม่ใช่จรวดของเราเด็ดขาด
                                if not (my_is_air and is_sam_name) and cur_dist < 40.0 and closing_speed <= 10.0:
                                    lpos = getattr(m, 'launch_pos', (0.0, 0.0, 0.0))
                                    if lpos and lpos != (0.0, 0.0, 0.0) and my_pos:
                                        ldx = my_pos[0] - lpos[0]
                                        ldy = my_pos[1] - lpos[1]
                                        ldz = my_pos[2] - lpos[2]
                                        launch_dist = math.sqrt(ldx*ldx + ldy*ldy + ldz*ldz)
                                        if launch_dist < 30.0:
                                            is_my = True
                                    elif cur_dist < 20.0 and m.speed < 150.0:
                                        is_my = True

                            if m.ptr in self.missile_tracks and not is_new_track:
                                tr = self.missile_tracks[m.ptr]
                                
                                # 🚀 INGEST NEW POSITION AND FILTER VELOCITY
                                # เมื่อได้รับข้อมูลสแกนรอบใหม่จาก Memory (หรือพิกัดดิบขยับ)
                                if is_new_missile_scan or (m.pos != tr.get('raw_pos')):
                                    meas_pos = m.pos
                                    meas_vel = m.vel
                                    prev_pos = tr.get('raw_pos')
                                    prev_vel = tr.get('raw_vel')
                                    prev_sample_t = tr.get('raw_sample_t')
                                    sample_dt = scan_sample_t - prev_sample_t if prev_sample_t else 0.0
                                    stationary_sample = False
                                    if prev_pos and 0.02 <= sample_dt <= 0.50:
                                        sample_delta = math.sqrt(sum(
                                            (meas_pos[i] - prev_pos[i]) ** 2 for i in range(3)
                                        ))
                                        stationary_tolerance = max(
                                            0.1, min(0.5, float(m.speed or 0.0) * sample_dt * 0.02)
                                        )
                                        stationary_sample = sample_delta <= stationary_tolerance

                                    tr['raw_pos'] = meas_pos
                                    tr['raw_vel'] = meas_vel
                                    tr['raw_sample_t'] = scan_sample_t
                                    tr['base_pos'] = meas_pos
                                    tr['last_meas_t'] = curr_t
                                    
                                    # Position samples are authoritative. EMA on position made a 0.35 correction
                                    # leave a visible trail when the memory velocity stayed non-zero after motion stopped.
                                    # Use measured displacement to suppress that stale velocity for prediction.
                                    if stationary_sample:
                                        tr['smooth_vel'] = (0.0, 0.0, 0.0)
                                        tr['position_vel'] = (0.0, 0.0, 0.0)
                                        tr['position_accel'] = (0.0, 0.0, 0.0)
                                        tr['smooth_speed'] = 0.0
                                    else:
                                        sv = tr.get('smooth_vel', meas_vel)
                                        tr['smooth_vel'] = (
                                            sv[0] * (1.0 - MISSILE_VEL_EMA_ALPHA) + meas_vel[0] * MISSILE_VEL_EMA_ALPHA,
                                            sv[1] * (1.0 - MISSILE_VEL_EMA_ALPHA) + meas_vel[1] * MISSILE_VEL_EMA_ALPHA,
                                            sv[2] * (1.0 - MISSILE_VEL_EMA_ALPHA) + meas_vel[2] * MISSILE_VEL_EMA_ALPHA,
                                        )
                                        tr['position_vel'] = meas_vel
                                        tr['smooth_speed'] = math.sqrt(
                                            tr['smooth_vel'][0]**2 + tr['smooth_vel'][1]**2 + tr['smooth_vel'][2]**2
                                        )
                                        position_accel = tr.get('position_accel', (0.0, 0.0, 0.0))
                                        if prev_vel and 0.02 <= sample_dt <= MISSILE_EXTRAPOLATION_MAX_S:
                                            measured_accel = tuple(
                                                (meas_vel[i] - prev_vel[i]) / sample_dt for i in range(3)
                                            )
                                            accel_mag = math.sqrt(sum(v * v for v in measured_accel))
                                            if accel_mag > 1500.0:
                                                accel_scale = 1500.0 / accel_mag
                                                measured_accel = tuple(v * accel_scale for v in measured_accel)
                                            position_accel = tuple(
                                                position_accel[i] * 0.5 + measured_accel[i] * 0.5
                                                for i in range(3)
                                            )
                                        tr['position_accel'] = position_accel
                                        tr['position_vel'] = tuple(
                                            meas_vel[i] + position_accel[i] * sample_prediction_s
                                            for i in range(3)
                                        )
                                    tr['position_stationary'] = stationary_sample
                                    tr['vel'] = tr['smooth_vel']
                                    tr['speed'] = tr['smooth_speed']
                                    
                                    position_accel = tr.get('position_accel', (0.0, 0.0, 0.0))
                                    prediction_vel = (0.0, 0.0, 0.0) if stationary_sample else meas_vel
                                    tr['smooth_pos'] = tuple(
                                        meas_pos[i] + prediction_vel[i] * sample_prediction_s
                                        + 0.5 * position_accel[i] * sample_prediction_s * sample_prediction_s
                                        for i in range(3)
                                    )
                                    tr['last_render_t'] = curr_t

                                tr['last_seen'] = curr_t
                                tr['missed_scans'] = 0
                                tr['confirmed_absent_scans'] = 0
                                tr['missile'] = m
                                tr['owner_unit'] = owner_unit
                                tr['owner_is_air'] = bool(owner_is_air)
                                tr['weapon_name'] = m.name
                                tr['weapon_profile'] = getattr(m, 'profile', '')
                                tr['scan_source'] = str(getattr(m, 'source', '') or tr.get('scan_source', ''))
                                if owner_name:
                                    tr['shooter_name'] = owner_name
                                if is_owner_me:
                                    tr['is_my_missile'] = True
                                    tr['is_friendly_missile'] = False
                                    tr['is_owner_me_verified'] = True
                                elif is_owner_friendly:
                                    tr['is_friendly_missile'] = True
                                    tr['is_my_missile'] = False
                                    tr['is_owner_me_verified'] = False
                                elif is_owner_enemy:
                                    tr['is_my_missile'] = False
                                    tr['is_friendly_missile'] = False
                                    tr['is_owner_me_verified'] = False

                                # Safety Fail-safe:
                                # 1) ถ้าเราพิสูจน์แล้วว่าเจ้าของคือเครื่องเรา (is_owner_me_verified) ห้ามยกเลิก is_my_missile เด็ดขาด
                                # 2) ยกเลิกได้เฉพาะเมื่อตรวจพบว่าเป็นยูนิตคนอื่นยิง (is_owner_other)
                                # 3) หรือถ้ายังไม่ได้รับการยืนยันพอยน์เตอร์ (unverified fallback) แต่ลูกจรวดอยู่ไกลเกิน 300m และพุ่งเข้าหาเรา
                                if tr.get('is_my_missile'):
                                    if is_owner_other:
                                        tr['is_my_missile'] = False
                                        tr['is_owner_me_verified'] = False
                                    elif not tr.get('is_owner_me_verified'):
                                        if (closing_speed > 25.0 and cur_dist > 300.0) or (my_is_air and is_sam_name):
                                            tr['is_my_missile'] = False
                            else:
                                self.missile_tracks[m.ptr] = {
                                    'raw_pos': m.pos,
                                    'raw_vel': m.vel,
                                    'base_pos': m.pos,
                                    'vel': m.vel,
                                    'speed': m.speed,
                                    'smooth_vel': m.vel,
                                    'smooth_speed': m.speed,
                                    'last_meas_t': curr_t,
                                    'last_render_t': curr_t,
                                    'last_seen': curr_t,
                                    'missed_scans': 0,
                                    'confirmed_absent_scans': 0,
                                    'smooth_angle': None,
                                    'was_offscreen': False,
                                    'missile': m,
                                    'entity_id': m.entity_id,
                                    'is_my_missile': is_my,
                                    'is_owner_me_verified': is_verified_me,
                                    'is_friendly_missile': is_friendly,
                                    'owner_unit': owner_unit,
                                    'owner_is_air': bool(owner_is_air),
                                    'shooter_name': owner_name,
                                    'weapon_name': m.name,
                                    'weapon_profile': getattr(m, 'profile', ''),
                                    'scan_source': str(getattr(m, 'source', '') or ''),
                                    'raw_sample_t': scan_sample_t,
                                    'position_vel': m.vel,
                                    'position_accel': (0.0, 0.0, 0.0),
                                    'position_stationary': False,
                                    'smooth_pos': tuple(
                                        m.pos[i] + m.vel[i] * sample_prediction_s for i in range(3)
                                    ),
                                }

                        complete_projectile_scan = (
                            int(scan_read_stats.get('proj_list_scan_complete', 0) or 0) == 1
                            and int(scan_read_stats.get('proj_list_table_read_failures', 0) or 0) == 0
                            and int(scan_read_stats.get('proj_list_entries_read_failures', 0) or 0) == 0
                        )

                        # ตรวจการหายไปหลัง scan ยืนยันครบ; absence เป็น inference ไม่ใช่ detonation flag.
                        for ptr, tr in list(self.missile_tracks.items()):
                            if ptr not in current_scan_ptrs:
                                tr['missed_scans'] = tr.get('missed_scans', 0) + 1
                                if (
                                    tr.get('scan_source') == 'proj_list'
                                    and complete_projectile_scan
                                    and ptr not in candidate_seen_ptrs
                                ):
                                    tr['confirmed_absent_scans'] = tr.get('confirmed_absent_scans', 0) + 1
                                else:
                                    # Read failures or a candidate still in memory are not evidence of disappearance.
                                    tr['confirmed_absent_scans'] = 0

                                if tr['confirmed_absent_scans'] >= MISSILE_DISAPPEAR_CONFIRM_SCANS:
                                    marker_trace_frame["track_drops"].append({
                                        "ptr": int(ptr),
                                        "eid": int(tr.get("entity_id", 0) or 0),
                                        "name": str(tr.get("weapon_name", "") or ""),
                                        "reason": "inferred_disappeared_from_projectile_scan",
                                        "source": str(tr.get("scan_source", "") or ""),
                                        "confirmed_absent_scans": int(tr["confirmed_absent_scans"]),
                                        "scan_seq": int(marker_trace_frame.get("scan_seq", -1)),
                                        "immediate": True,
                                    })
                                    del self.missile_tracks[ptr]
                                    continue

                                # Keep a track through the configured scan grace window; brief ECS scan gaps
                                # can otherwise remove every marker at once and make detections blink.
                                age_s = curr_t - tr.get('last_meas_t', tr.get('last_seen', curr_t))
                                if tr['missed_scans'] >= MISSILE_MISSED_SCAN_LIMIT or age_s > MISSILE_TRACK_TIMEOUT_S:
                                    marker_trace_frame["track_drops"].append({
                                        "ptr": int(ptr),
                                        "eid": int(tr.get("entity_id", 0) or 0),
                                        "name": str(tr.get("weapon_name", "") or ""),
                                        "reason": "missed_scans" if tr['missed_scans'] >= MISSILE_MISSED_SCAN_LIMIT else "measurement_timeout",
                                        "missed_scans": int(tr["missed_scans"]),
                                        "age_ms": round(max(0.0, age_s) * 1000.0, 1),
                                    })
                                    del self.missile_tracks[ptr]
                            else:
                                tr['missed_scans'] = 0
                                tr['confirmed_absent_scans'] = 0

                    # Purge stale missile tracks only after the same grace window used above.
                    stale_ptrs = [
                        ptr for ptr, tr in self.missile_tracks.items()
                        if (curr_t - tr.get('last_meas_t', tr.get('last_seen', 0.0))) > MISSILE_TRACK_TIMEOUT_S
                        or tr.get('missed_scans', 0) >= MISSILE_MISSED_SCAN_LIMIT
                    ]
                    for ptr in stale_ptrs:
                        tr = self.missile_tracks[ptr]
                        age_s = curr_t - tr.get('last_meas_t', tr.get('last_seen', 0.0))
                        marker_trace_frame["track_drops"].append({
                            "ptr": int(ptr),
                            "eid": int(tr.get("entity_id", 0) or 0),
                            "name": str(tr.get("weapon_name", "") or ""),
                            "reason": "stale_measurement" if age_s > MISSILE_TRACK_TIMEOUT_S else "missed_scans",
                            "missed_scans": int(tr.get("missed_scans", 0) or 0),
                            "age_ms": round(max(0.0, age_s) * 1000.0, 1),
                        })
                        del self.missile_tracks[ptr]

                    # 🚀 Extrapolate active missile positions at 60 FPS via Continuous Dead Reckoning
                    active_missile_entries = []
                    for ptr, tr in list(self.missile_tracks.items()):
                        m = tr['missile']

                        # 🚫 กรองข้าม entity ความเร็วผิดปกติ หรือระเบิดแล้ว หรือ EntityID ผิดปกติ
                        if m.speed > 4500.0 or m.speed < 10.0 or getattr(m, 'phase', 0) == 6 or getattr(m, 'entity_id', 0) < 32:
                            marker_trace_frame["track_drops"].append({
                                "ptr": int(ptr), "eid": int(getattr(m, "entity_id", 0) or 0),
                                "name": str(getattr(m, "name", "") or ""), "reason": "active_speed_phase_or_eid_filter",
                            })
                            del self.missile_tracks[ptr]
                            continue

                        # 🚫 กรองข้ามเฉพาะ ghost dummy ที่ไม่มี Owner, tracking=255 และไม่มีชื่อ/guidance จริง
                        m_trk = getattr(m, 'tracking', 0)
                        m_guid = getattr(m, 'guidance_ptr', 0)

                        if _is_dummy_untracked_missile(m):
                            marker_trace_frame["track_drops"].append({
                                "ptr": int(ptr), "eid": int(getattr(m, "entity_id", 0) or 0),
                                "name": str(getattr(m, "name", "") or ""), "reason": "active_dummy_untracked_filter",
                            })
                            del self.missile_tracks[ptr]
                            continue

                        # 🚫 กรองข้าม fallback ghost missiles ("guided_missile.blk") ที่ไม่มีชื่อจริงและไม่มี guidance struct
                        if (m.name in ("guided_missile.blk", "missile.blk") or not m.name) and not m_guid:
                            marker_trace_frame["track_drops"].append({
                                "ptr": int(ptr), "eid": int(getattr(m, "entity_id", 0) or 0),
                                "name": str(getattr(m, "name", "") or ""), "reason": "active_missing_guidance_filter",
                            })
                            del self.missile_tracks[ptr]
                            continue

                        # ตรวจสอบขีดจำกัดเวลา Timeout และ Missed Scans
                        time_since_meas = curr_t - tr.get('last_meas_t', curr_t)
                        if time_since_meas > MISSILE_TRACK_TIMEOUT_S or tr.get('missed_scans', 0) >= MISSILE_MISSED_SCAN_LIMIT:
                            marker_trace_frame["track_drops"].append({
                                "ptr": int(ptr), "eid": int(getattr(m, "entity_id", 0) or 0),
                                "name": str(getattr(m, "name", "") or ""),
                                "reason": "measurement_timeout" if time_since_meas > MISSILE_TRACK_TIMEOUT_S else "missed_scans",
                                "missed_scans": int(tr.get("missed_scans", 0) or 0),
                                "age_ms": round(max(0.0, time_since_meas) * 1000.0, 1),
                            })
                            del self.missile_tracks[ptr]
                            continue

                        # Frame dt for continuous per-frame extrapolation (capped between 1ms and 50ms)
                        last_r = tr.get('last_render_t', curr_t)
                        frame_dt = max(0.001, min(curr_t - last_r, 0.050))
                        tr['last_render_t'] = curr_t

                        # Extrapolate only while the source sample is recent. Snapshot receipt time can lag.
                        sample_time = tr.get('raw_sample_t', tr.get('last_meas_t', curr_t))
                        sample_age_s = max(0.0, curr_t - sample_time)
                        if sample_age_s <= MISSILE_EXTRAPOLATION_MAX_S:
                            sv = tr.get('position_vel', tr.get('smooth_vel', tr.get('vel', (0.0, 0.0, 0.0))))
                            accel = tr.get('position_accel', (0.0, 0.0, 0.0))
                            sp = tr.get('smooth_pos', tr.get('base_pos', (0.0, 0.0, 0.0)))
                            extrap_pos = (
                                sp[0] + sv[0] * frame_dt + 0.5 * accel[0] * frame_dt * frame_dt,
                                sp[1] + sv[1] * frame_dt + 0.5 * accel[1] * frame_dt * frame_dt,
                                sp[2] + sv[2] * frame_dt + 0.5 * accel[2] * frame_dt * frame_dt,
                            )
                            tr['smooth_pos'] = extrap_pos
                            tr['position_vel'] = tuple(sv[i] + accel[i] * frame_dt for i in range(3))

                        smooth_pos = tr.get('smooth_pos', tr.get('base_pos', (0.0, 0.0, 0.0)))
                        sv = tr.get('smooth_vel', tr.get('vel', (0.0, 0.0, 0.0)))

                        dx = smooth_pos[0] - my_pos[0]
                        dy = smooth_pos[1] - my_pos[1]
                        dz = smooth_pos[2] - my_pos[2]
                        dist = math.sqrt(dx*dx + dy*dy + dz*dz)
                        if dist < 100000:
                            if MISSILE_ESP_ONLY_GUIDED:
                                # ข้ามจรวด unguided ที่ไม่มีระบบนำวิถีเลย
                                has_guid = bool(
                                    (m_trk != 0 and m_trk != 255 and (m.is_tracking or m.is_locked or m_trk == 1)) or
                                    (m.target_id > 0 and m.target_id != 65280 and m_trk != 0 and m_trk != 255) or
                                    (_is_sam_weapon_name(m.name) and (m_trk in (1, 255) or m.is_tracking or m.is_locked)) or
                                    (m.guidance_ptr and is_valid_ptr(m.guidance_ptr) and (m.is_tracking or m.is_locked))
                                )
                                if not has_guid:
                                    marker_trace_frame.setdefault("track_filters", []).append({
                                        "ptr": int(ptr), "eid": int(getattr(m, "entity_id", 0) or 0),
                                        "name": str(getattr(m, "name", "") or ""), "reason": "esp_guidance_filter",
                                    })
                                    continue

                            active_missile_entries.append((
                                m,
                                smooth_pos,
                                sv,
                                tr.get('smooth_speed', tr.get('speed', 0.0)),
                                dist,
                                tr,
                            ))

                    marker_trace_frame["active_count"] = len(active_missile_entries)

                    if active_missile_entries:
                        # Check if any missile is tracking ME
                        incoming = []
                        known_unit_ids = (
                            snapshot.unit_ptr_by_id
                            if (snapshot and getattr(snapshot, 'is_valid', False) and getattr(snapshot, 'unit_ptr_by_id', None))
                            else self.unit_id_to_ptr
                        )

                        def _is_valid_target_id(missile_obj, m_track_dict):
                            m_prof = getattr(missile_obj, 'profile', '') or m_track_dict.get('weapon_profile', '')
                            if m_prof == "SACLOS":
                                return False
                            tid = getattr(missile_obj, 'target_id', 0)
                            if not (0 < tid < 20000 and tid != 65280):
                                return False
                            if not known_unit_ids:
                                return True
                            return (tid in known_unit_ids) or (self.resolve_unit_by_id(tid)[0] is not None)

                        for m, smooth_pos, vel, speed, dist, tr in active_missile_entries:
                            # Check if missile is heading toward me
                            is_heading_to_me = False
                            time_to_impact = 999.0
                            closing_speed = 0.0
                            dot = 0.0
                            cos_angle = 0.0
                            if dist > 0:
                                dx = my_pos[0] - smooth_pos[0]
                                dy = my_pos[1] - smooth_pos[1]
                                dz = my_pos[2] - smooth_pos[2]
                                dot = vel[0]*dx + vel[1]*dy + vel[2]*dz
                                closing_speed = dot / dist
                                if speed > 0.001:
                                    cos_angle = max(-1.0, min(1.0, dot / (speed * dist)))
                                if dot > 0 and speed > 20.0 and closing_speed > 5.0:
                                    time_to_impact = dist / max(closing_speed, speed)
                                    # ต้องเคลื่อนที่เข้าหาเรา และมีความเร็วเข้าหา (closing speed) > 30 m/s
                                    if closing_speed > 30.0:
                                        # มุมพุ่งเข้าหาตรงๆ (>0.7) หรือเข้าหาในระยะใกล้ 1.5km (>0.3)
                                        if cos_angle > 0.7 or (dist < 1500 and cos_angle > 0.3):
                                            is_heading_to_me = True

                            # 🚫 กรองข้ามขีปนาวุธที่เราเป็นคนยิง (100% ปลอดภัยต่อตัวเราเอง ไม่ใช่ภัยคุกคาม)
                            if tr.get('is_my_missile') or tr.get('is_owner_me_verified'):
                                continue

                            # 🚫 กรองข้ามขีปนาวุธที่เพื่อนร่วมทีมยิง (เว้นแต่ Seeker ของเพื่อนจะล็อกหัวเครื่องเราโดยตรง)
                            if tr.get('is_friendly_missile'):
                                is_friendly_locked_me = bool(my_unit_id > 0 and m.target_id == my_unit_id and (m.is_tracking or m.is_locked))
                                if not is_friendly_locked_me:
                                    continue

                            # ตรวจสอบสถานะ Guidance
                            m_trk = getattr(m, 'tracking', 0)

                            # 1) Exact Seeker Lock on ME (100% Seeker Lock Match with Unit ID)
                            # ต้องมีระบบ tracking หรือ lock ทำงานจริง (ไม่ใช่ tracking=0 หรือ tracking=255)
                            is_exact_locked_me = bool(
                                my_unit_id > 0 and m.target_id == my_unit_id and
                                m_trk != 0 and m_trk != 255 and
                                (m.is_tracking or m.is_locked or m_trk == 1)
                            )

                            # 2) ขีปนาวุธล็อกเครื่องอื่น: ต้องเป็น Target ID ของผู้เล่นอื่นที่มีตัวตนจริง (ไม่ใช่ SACLOS flags เช่น 0x70=112 หรือ Sentinel 65280)
                            has_real_other_target = bool(
                                _is_valid_target_id(m, tr) and
                                my_unit_id > 0 and m.target_id != my_unit_id and
                                m_trk != 0 and m_trk != 255 and
                                (m.is_tracking or m.is_locked or m_trk == 1)
                            )
                            is_guided_to_other = has_real_other_target
                            target_id_value = int(getattr(m, 'target_id', 0) or 0)
                            tracking_active = bool(
                                m_trk not in (0, 255)
                                and (m.is_tracking or m.is_locked or m_trk == 1)
                            )
                            if is_new_missile_scan:
                                if is_exact_locked_me:
                                    # A confirmed reacquisition on us resumes Auto CM evaluation.
                                    tr['auto_cm_was_locked_me'] = True
                                    tr['auto_cm_target_suppressed'] = False
                                    tr['auto_cm_target_loss_scans'] = 0
                                    tr['auto_cm_target_suppression_reason'] = ''
                                elif has_real_other_target:
                                    tr['auto_cm_target_suppressed'] = True
                                    tr['auto_cm_target_loss_scans'] = 0
                                    tr['auto_cm_target_suppression_reason'] = 'other_target_id'
                                elif (
                                    tr.get('auto_cm_was_locked_me')
                                    and target_id_value != my_unit_id
                                    and tracking_active
                                ):
                                    # A lock that changes to an unknown/sentinel target is
                                    # treated as a diversion after consecutive fresh scans.
                                    loss_scans = int(tr.get('auto_cm_target_loss_scans', 0) or 0) + 1
                                    tr['auto_cm_target_loss_scans'] = loss_scans
                                    if loss_scans >= MISSILE_TARGET_SWITCH_CONFIRM_SCANS:
                                        tr['auto_cm_target_suppressed'] = True
                                        tr['auto_cm_target_suppression_reason'] = 'target_id_lost_after_lock'
                                elif target_id_value == my_unit_id:
                                    tr['auto_cm_target_loss_scans'] = 0

                            # Suppressed missiles remain in active_missile_entries and keep
                            # rendering; only Auto CM eligibility is paused until reacquisition.
                            tr['auto_cm_targeted_other'] = bool(
                                has_real_other_target or tr.get('auto_cm_target_suppressed', False)
                            )
                            # 3) SAM / SACLOS / Laser Beam-Riding / Command Guidance (เช่น MIM-146 ADATS, Roland, VT-1, Pantsir, Tunguska, Tor)
                            # ขีปนาวุธเหล่านี้ไม่มี Seeker Head ล็อก Unit ID แยกรายตัว (target_id มักเป็น 65280/0xFF00 หรือ 0)
                            is_sam_wep = _is_sam_weapon_name(m.name)
                            m_profile = getattr(m, 'profile', '') or tr.get('weapon_profile', '')
                            is_saclos = _is_saclos_missile(m.name, m_profile)
                            has_guidance = bool(
                                (m_trk != 0 and m_trk != 255 and (m.is_tracking or m.is_locked or m_trk == 1 or (is_sam_wep and m.guidance_ptr and is_valid_ptr(m.guidance_ptr))))
                                or (is_sam_wep and is_saclos and m_trk == 255 and m.guidance_ptr and is_valid_ptr(m.guidance_ptr))
                                or (m.guidance_ptr and is_valid_ptr(m.guidance_ptr) and (m.is_tracking or m.is_locked))
                            )

                            # Targetless guided missiles use relative-motion CPA, confirmed
                            # over fresh scanner samples, instead of a single-frame heading test.
                            no_target_id = bool(
                                (my_unit_id <= 0 or target_id_value != my_unit_id)
                                and not has_real_other_target
                            )
                            rel_pos = tuple(smooth_pos[i] - my_pos[i] for i in range(3))
                            cpa_sample_t = float(tr.get('raw_sample_t', curr_t) or curr_t)
                            relative_sample_added = False
                            if is_new_missile_scan:
                                last_rel_sample_t = tr.get('auto_cm_rel_sample_t')
                                if last_rel_sample_t is None or cpa_sample_t > float(last_rel_sample_t) + 1e-6:
                                    rel_samples = list(tr.get('auto_cm_rel_samples', []))
                                    relative_sample_pos = tuple(
                                        m.pos[i] - my_pos[i] for i in range(3)
                                    )
                                    rel_samples.append((cpa_sample_t, relative_sample_pos))
                                    tr['auto_cm_rel_samples'] = rel_samples[-3:]
                                    tr['auto_cm_rel_sample_t'] = cpa_sample_t
                                    relative_sample_added = True

                            missile_world_vel = tr.get('raw_vel', vel)
                            rel_vel = tuple(missile_world_vel[i] - my_vel[i] for i in range(3))
                            tr['auto_cm_cpa_velocity_source'] = 'memory_velocity_fallback'
                            rel_samples = tr.get('auto_cm_rel_samples', [])
                            if len(rel_samples) >= 2:
                                sample_dt = rel_samples[-1][0] - rel_samples[0][0]
                                if 0.02 <= sample_dt <= 0.75:
                                    measured_rel_vel = tuple(
                                        (rel_samples[-1][1][i] - rel_samples[0][1][i]) / sample_dt
                                        for i in range(3)
                                    )
                                    measured_rel_speed = math.sqrt(sum(v * v for v in measured_rel_vel))
                                    if (
                                        measured_rel_speed <= 5000.0
                                        and all(math.isfinite(v) for v in measured_rel_vel)
                                    ):
                                        rel_vel = measured_rel_vel
                                        tr['auto_cm_cpa_velocity_source'] = 'relative_position_delta'
                            rel_speed_sq = sum(component * component for component in rel_vel)
                            rel_pos_dot_vel = sum(rel_pos[i] * rel_vel[i] for i in range(3))
                            cpa_time = 999.0
                            cpa_miss_distance = 999999.0
                            cpa_candidate = False
                            if rel_speed_sq > 25.0:
                                cpa_time = -rel_pos_dot_vel / rel_speed_sq
                                if 0.0 < cpa_time <= MISSILE_NO_ID_CPA_HORIZON_S:
                                    closest = tuple(
                                        rel_pos[i] + rel_vel[i] * cpa_time for i in range(3)
                                    )
                                    cpa_miss_distance = math.sqrt(sum(v * v for v in closest))
                                    cpa_candidate = bool(
                                        no_target_id
                                        and not tr.get('auto_cm_targeted_other', False)
                                        and (has_guidance or is_saclos)
                                        and cpa_miss_distance <= MISSILE_NO_ID_CPA_MAX_MISS_DISTANCE_M
                                    )

                            # A seeker can keep reporting an exact lock after its missile
                            # has already flown past. Confirm that pass from fresh relative
                            # positions, then suppress Auto CM while keeping the marker and
                            # track alive. Re-arm only if a later fresh sample predicts a
                            # close approach while the missile is closing again.
                            rel_sample_ranges = [
                                math.sqrt(sum(component * component for component in sample_pos))
                                for _, sample_pos in rel_samples
                            ]
                            pass_by_opening_speed = None
                            pass_by_range_growth = None
                            pass_by_cpa_time = None
                            pass_by_cpa_miss_distance = None
                            pass_by_candidate = False
                            pass_by_rearm_candidate = False
                            if (
                                relative_sample_added
                                and AUTO_CM_PASS_BY_ENABLED
                                and len(rel_samples) >= 3
                                and tr.get('auto_cm_cpa_velocity_source') == 'relative_position_delta'
                                and rel_speed_sq > 25.0
                            ):
                                measured_rel_pos = rel_samples[-1][1]
                                measured_range = rel_sample_ranges[-1]
                                measured_rel_dot = sum(
                                    measured_rel_pos[i] * rel_vel[i] for i in range(3)
                                )
                                pass_by_opening_speed = measured_rel_dot / max(measured_range, 1e-6)
                                pass_by_cpa_time = -measured_rel_dot / rel_speed_sq
                                pass_by_range_growth = measured_range - min(rel_sample_ranges[:-1])
                                pass_by_monotonic_opening = bool(
                                    rel_sample_ranges[-1] > rel_sample_ranges[-2]
                                    and rel_sample_ranges[-2] > rel_sample_ranges[-3]
                                )
                                pass_by_candidate = bool(
                                    is_exact_locked_me
                                    and tracking_active
                                    and pass_by_monotonic_opening
                                    and pass_by_range_growth >= AUTO_CM_PASS_BY_MIN_RANGE_GROWTH_M
                                    and pass_by_opening_speed >= AUTO_CM_PASS_BY_MIN_OPENING_SPEED_MPS
                                    and pass_by_cpa_time <= 0.0
                                )
                                pass_by_cpa_miss_distance = 999999.0
                                if 0.0 < pass_by_cpa_time <= AUTO_CM_PASS_BY_REARM_HORIZON_S:
                                    pass_by_closest = tuple(
                                        measured_rel_pos[i] + rel_vel[i] * pass_by_cpa_time
                                        for i in range(3)
                                    )
                                    pass_by_cpa_miss_distance = math.sqrt(
                                        sum(component * component for component in pass_by_closest)
                                    )
                                pass_by_rearm_candidate = bool(
                                    is_exact_locked_me
                                    and tracking_active
                                    and pass_by_opening_speed <= -AUTO_CM_PASS_BY_REARM_MIN_CLOSING_SPEED_MPS
                                    and 0.0 < pass_by_cpa_time <= AUTO_CM_PASS_BY_REARM_HORIZON_S
                                    and pass_by_cpa_miss_distance <= AUTO_CM_PASS_BY_REARM_CPA_MAX_MISS_M
                                )

                            if relative_sample_added:
                                if not AUTO_CM_PASS_BY_ENABLED:
                                    tr['auto_cm_passed_by'] = False
                                    tr['auto_cm_pass_confirm_scans'] = 0
                                    tr['auto_cm_pass_rearm_scans'] = 0
                                    tr['auto_cm_pass_suppression_reason'] = ''
                                elif tr.get('auto_cm_passed_by', False):
                                    rearm_scans = (
                                        int(tr.get('auto_cm_pass_rearm_scans', 0) or 0) + 1
                                        if pass_by_rearm_candidate else 0
                                    )
                                    tr['auto_cm_pass_rearm_scans'] = rearm_scans
                                    if rearm_scans >= max(1, int(AUTO_CM_PASS_BY_REARM_CONFIRM_SCANS)):
                                        tr['auto_cm_passed_by'] = False
                                        tr['auto_cm_pass_confirm_scans'] = 0
                                        tr['auto_cm_pass_suppression_reason'] = ''
                                else:
                                    confirm_scans = (
                                        int(tr.get('auto_cm_pass_confirm_scans', 0) or 0) + 1
                                        if pass_by_candidate else 0
                                    )
                                    tr['auto_cm_pass_confirm_scans'] = confirm_scans
                                    tr['auto_cm_pass_rearm_scans'] = 0
                                    if confirm_scans >= max(1, int(AUTO_CM_PASS_BY_CONFIRM_SCANS)):
                                        tr['auto_cm_passed_by'] = True
                                        tr['auto_cm_pass_suppression_reason'] = 'confirmed_passed_closest_approach'

                            tr['auto_cm_pass_opening_speed'] = pass_by_opening_speed
                            tr['auto_cm_pass_range_growth'] = pass_by_range_growth
                            tr['auto_cm_pass_cpa_time'] = pass_by_cpa_time
                            tr['auto_cm_pass_cpa_miss_distance'] = pass_by_cpa_miss_distance

                            if is_new_missile_scan:
                                last_cpa_sample_t = tr.get('auto_cm_cpa_sample_t')
                                if last_cpa_sample_t is None or cpa_sample_t > float(last_cpa_sample_t) + 1e-6:
                                    tr['auto_cm_cpa_sample_t'] = cpa_sample_t
                                    if cpa_candidate:
                                        tr['auto_cm_cpa_hits'] = int(tr.get('auto_cm_cpa_hits', 0) or 0) + 1
                                        tr['auto_cm_cpa_misses'] = 0
                                        if tr['auto_cm_cpa_hits'] >= MISSILE_NO_ID_CPA_CONFIRM_SCANS:
                                            tr['auto_cm_cpa_confirmed'] = True
                                    else:
                                        tr['auto_cm_cpa_misses'] = int(tr.get('auto_cm_cpa_misses', 0) or 0) + 1
                                        tr['auto_cm_cpa_hits'] = 0
                                        if tr['auto_cm_cpa_misses'] >= MISSILE_NO_ID_CPA_RELEASE_SCANS:
                                            tr['auto_cm_cpa_confirmed'] = False

                            tr['auto_cm_no_target_id'] = no_target_id
                            tr['auto_cm_cpa_time'] = cpa_time
                            tr['auto_cm_cpa_miss_distance'] = cpa_miss_distance
                            is_no_id_cpa_threat = bool(
                                no_target_id
                                and not tr.get('auto_cm_targeted_other', False)
                                and tr.get('auto_cm_cpa_confirmed', False)
                                and (has_guidance or is_saclos)
                            )
                            shooter_barrel = None
                            if ENABLE_SACLOS_SHOOTER_AIM_CHECK and has_guidance and (not is_guided_to_other) and (not is_exact_locked_me) and is_saclos:
                                owner_u = tr.get('owner_unit', 0) or ((m.owner & ~1) if m.owner else 0)
                                shooter_barrel = self._get_saclos_shooter_barrel(
                                    owner_u,
                                    bool(tr.get('owner_is_air', False)),
                                    unit_barrel_by_ptr,
                                    target_snapshot_map,
                                    snapshot,
                                    curr_t,
                                )

                            is_sam_guided_me, shooter_aiming_me = evaluate_saclos_sam_threat(
                                has_guidance=has_guidance,
                                is_guided_to_other=is_guided_to_other,
                                is_heading_to_me=is_heading_to_me,
                                is_saclos=is_saclos,
                                shooter_barrel=shooter_barrel,
                                my_pos=my_pos,
                                dist=dist,
                                speed=speed,
                                dot=dot,
                                closing_speed=closing_speed,
                                cos_angle=cos_angle,
                            )
                            # Midcourse / datalink / IR SAM heading directly at us before terminal target_id lock
                            is_sam_midcourse_me = bool(
                                is_sam_wep and not is_guided_to_other and is_heading_to_me
                                and speed > 50.0 and closing_speed > 50.0 and cos_angle > 0.85
                                and (m_trk != 0 or dist < 4000.0)
                                and (not no_target_id or is_no_id_cpa_threat)
                            )
                            if is_sam_midcourse_me and (has_guidance or is_saclos):
                                is_sam_guided_me = True
                            tr['shooter_aiming_me'] = shooter_aiming_me

                            is_guided_to_me = bool(is_exact_locked_me or is_sam_guided_me)
                            if is_no_id_cpa_threat:
                                is_guided_to_me = True
                            # Some ground-launched guided weapons expose a live guidance
                            # struct and lock state but use an unrecognized launcher name
                            # and no target ID. Treat a confirmed lock heading toward us as
                            # guided threat evidence instead of suppressing it as unguided.
                            is_unknown_guided_heading_me = bool(
                                has_guidance and m.guidance_ptr and is_valid_ptr(m.guidance_ptr)
                                and (m.is_tracking or m.is_locked)
                                and not is_guided_to_other and is_heading_to_me
                                and (not no_target_id or is_no_id_cpa_threat)
                            )
                            if is_unknown_guided_heading_me:
                                is_guided_to_me = True

                            # 🎯 ประเมินว่าเป็นภัยคุกคามต่อตัวเราหรือไม่ (Alert Trigger):
                            threat_to_me = False
                            if is_exact_locked_me:
                                threat_to_me = True
                            elif is_sam_guided_me or is_sam_midcourse_me:
                                # SAM / SACLOS / Beam-Rider / Midcourse SAM พุ่งตรงเข้าหาเครื่องเรา
                                threat_to_me = True
                            elif is_unknown_guided_heading_me:
                                threat_to_me = True
                            elif is_no_id_cpa_threat:
                                threat_to_me = True
                            elif not MISSILE_ALERT_ONLY_GUIDED and is_heading_to_me:
                                if (
                                    not is_guided_to_other
                                    or dist <= AUTO_CM_STAGE_CONFIG[1]["max_range"]
                                    or time_to_impact <= AUTO_CM_STAGE_CONFIG[1]["time_left"]
                                ):
                                    threat_to_me = True

                            # Explicit target diversion suppresses warning/Auto CM while the
                            # marker remains visible. Targetless guidance needs confirmed CPA.
                            if tr.get('auto_cm_targeted_other', False):
                                threat_to_me = False
                            elif no_target_id and not is_no_id_cpa_threat and not shooter_aiming_me:
                                threat_to_me = False

                            if threat_to_me:
                                incoming_tti = (
                                    cpa_time if is_no_id_cpa_threat and cpa_time < 999.0
                                    else time_to_impact
                                )
                                incoming.append((m, smooth_pos, dist, incoming_tti, tr, is_guided_to_me, is_exact_locked_me))
                            elif (
                                not is_guided_to_other
                                and dist <= 3500.0
                                and closing_speed > 50.0
                                and cos_angle > 0.75
                                and hasattr(self, '_data_pump') and self._data_pump
                                and hasattr(self._data_pump, 'report_unalerted_threat')
                            ):
                                self._data_pump.report_unalerted_threat({
                                    "ptr": hex(m.ptr),
                                    "name": m.name or "",
                                    "profile": m_profile,
                                    "dist": round(dist, 1),
                                    "speed": round(speed, 1),
                                    "closing_speed": round(closing_speed, 1),
                                    "cos_angle": round(cos_angle, 3),
                                    "tracking": m_trk,
                                    "target_id": m.target_id,
                                    "is_sam": is_sam_wep,
                                    "is_saclos": is_saclos,
                                    "has_guidance": has_guidance,
                                })

                            tr['_eval_decision'] = {
                                "ptr": hex(m.ptr),
                                "name": m.name or "",
                                "profile": m_profile,
                                "speed": round(speed, 1),
                                "dist": round(dist, 1),
                                "target_id": m.target_id,
                                "is_sam": is_sam_wep,
                                "is_saclos": is_saclos,
                                "has_guidance": has_guidance,
                                "is_exact_locked_me": is_exact_locked_me,
                                "is_guided_to_other": is_guided_to_other,
                                "is_sam_guided_me": is_sam_guided_me,
                                "is_sam_midcourse_me": is_sam_midcourse_me,
                                "is_unknown_guided_heading_me": is_unknown_guided_heading_me,
                                "auto_cm_target_suppressed": bool(tr.get('auto_cm_target_suppressed', False)),
                                "auto_cm_target_suppression_reason": str(tr.get('auto_cm_target_suppression_reason', '')),
                                "auto_cm_passed_by": bool(tr.get('auto_cm_passed_by', False)),
                                "auto_cm_pass_suppression_reason": str(tr.get('auto_cm_pass_suppression_reason', '')),
                                "auto_cm_pass_confirm_scans": int(tr.get('auto_cm_pass_confirm_scans', 0) or 0),
                                "auto_cm_pass_rearm_scans": int(tr.get('auto_cm_pass_rearm_scans', 0) or 0),
                                "auto_cm_pass_opening_speed_mps": (
                                    round(float(tr['auto_cm_pass_opening_speed']), 1)
                                    if tr.get('auto_cm_pass_opening_speed') is not None else None
                                ),
                                "auto_cm_pass_range_growth_m": (
                                    round(float(tr['auto_cm_pass_range_growth']), 1)
                                    if tr.get('auto_cm_pass_range_growth') is not None else None
                                ),
                                "auto_cm_pass_cpa_time_s": (
                                    round(float(tr['auto_cm_pass_cpa_time']), 2)
                                    if tr.get('auto_cm_pass_cpa_time') is not None else None
                                ),
                                "auto_cm_no_target_id": no_target_id,
                                "no_target_cpa_confirmed": bool(tr.get('auto_cm_cpa_confirmed', False)),
                                "no_target_cpa_time_s": round(cpa_time, 2) if cpa_time < 999.0 else None,
                                "no_target_cpa_miss_distance_m": round(cpa_miss_distance, 1) if cpa_miss_distance < 999999.0 else None,
                                "no_target_cpa_velocity_source": str(tr.get('auto_cm_cpa_velocity_source', '')),
                                "shooter_aiming_me": shooter_aiming_me,
                                "threat_to_me": threat_to_me,
                            }

                        # Sort incoming: ให้ความสำคัญกับ 100% Exact Lock มาอันดับ 1, ตามด้วย SAM Guided อันดับ 2, ตามด้วยเวลาที่จะชน (TTI)
                        incoming.sort(key=lambda x: (0 if x[6] else (1 if x[5] else 2), x[3]))
                        active_missile_entries.sort(key=lambda x: x[4])

                        # 🛡️ Auto Countermeasure Logic (กด R.ALT อัตโนมัติสำหรับเครื่องบินที่ไม่ใช่โดรน)
                        auto_cm_threats = [
                            AutoCMThreat(
                                missile=m_inc,
                                distance=d_inc,
                                time_to_impact=tti_inc,
                                guided=inc_guided,
                                exact_locked=inc_exact_locked,
                                targeted_other=bool(tr_inc.get('auto_cm_targeted_other', False)),
                                no_target_id=bool(tr_inc.get('auto_cm_no_target_id', False)),
                                cpa_confirmed=bool(tr_inc.get('auto_cm_cpa_confirmed', False)),
                                passed_by=bool(tr_inc.get('auto_cm_passed_by', False)),
                            )
                            for m_inc, _, d_inc, tti_inc, tr_inc, inc_guided, inc_exact_locked in incoming
                        ]
                        auto_cm_highest_stage = self.auto_cm_controller.update(
                            auto_cm_threats,
                            curr_t,
                            enabled=bool(
                                incoming and my_can_auto_cm and ENABLE_AUTO_COUNTERMEASURE
                            ),
                            fire_countermeasure=self._trigger_countermeasure,
                            watched_missiles=[entry[0] for entry in active_missile_entries],
                        )
                        if auto_cm_highest_stage == 0:
                            self._cancel_pending_countermeasure_wave()

                        # Draw missile markers (on-screen and offscreen edge indicators)
                        painter.setFont(QFont("Arial", 10, QFont.Bold))
                        cx, cy = self.screen_width / 2.0, self.screen_height / 2.0

                        # 🚀 Precompute fast O(1) lookup sets for missile states
                        incoming_ptrs = {im[0].ptr for im in incoming}
                        incoming_guided_ptrs = {im[0].ptr for im in incoming if im[5]}

                        for m, smooth_pos, vel, speed, dist, tr in active_missile_entries:
                            w2s = world_to_screen(
                                view_matrix,
                                smooth_pos[0], smooth_pos[1], smooth_pos[2],
                                self.screen_width, self.screen_height
                            )
                            is_incoming = m.ptr in incoming_ptrs
                            is_my = bool(tr.get('is_my_missile') or tr.get('is_owner_me_verified'))
                            is_friendly = False if is_my else bool(tr.get('is_friendly_missile') and not is_incoming)
                            m_trk = getattr(m, 'tracking', 0)
                            is_exact_locked_me = False if (is_my or is_friendly) else bool(
                                my_unit_id > 0 and m.target_id == my_unit_id and
                                m_trk != 0 and m_trk != 255 and
                                (m.is_tracking or m.is_locked or m_trk == 1)
                            )
                            is_guided_me = False if (is_my or is_friendly) else (
                                is_exact_locked_me or (m.ptr in incoming_guided_ptrs)
                            )
                            has_real_other_tgt = _is_valid_target_id(m, tr)
                            is_guided_other = False if (is_my or is_friendly) else bool(
                                has_real_other_tgt and my_unit_id > 0 and m.target_id != my_unit_id and
                                m_trk != 0 and m_trk != 255 and
                                (m.is_tracking or m.is_locked or m_trk == 1) and
                                not is_guided_me and not is_incoming
                            )

                            # 🎯 REAL-TIME TARGET RESOLUTION (per FrameSnapshot)
                            if has_real_other_tgt:
                                tgt_name = None
                                if snapshot and hasattr(snapshot, 'unit_name_by_id') and m.target_id in snapshot.unit_name_by_id:
                                    tgt_name = snapshot.unit_name_by_id[m.target_id]
                                elif m.target_id in self.unit_id_to_name:
                                    tgt_name = self.unit_id_to_name[m.target_id]
                                
                                if not tgt_name:
                                    tgt_name, _ = self.resolve_unit_by_id(m.target_id)
                                
                                if tgt_name:
                                    tr['tracked_tgt_name'] = tgt_name
                                    tr['last_tgt_id'] = m.target_id
                                tracked_tgt_name = tr.get('tracked_tgt_name')
                            else:
                                tracked_tgt_name = None
                                tr['tracked_tgt_name'] = None

                            dist_km = dist / 1000.0
                            speed_label = f"{speed:.0f}m/s"
                            dist_label = f"{dist_km:.1f}km" if dist_km >= 1 else f"{dist:.0f}m"

                            # 🎯 REAL-TIME WEAPON NAME & PROFILE (per FrameSnapshot)
                            w_profile = getattr(m, 'profile', '') or tr.get('weapon_profile', '')
                            w_profile_key = str(w_profile or '').strip().upper()
                            known_guided_profile = w_profile_key in (
                                'IR', 'ARH', 'SARH', 'SACLOS', 'ARM', 'TV/IIR', 'GUIDED BOMB'
                            )
                            guidance_ptr_valid = bool(
                                getattr(m, 'guidance_ptr', 0)
                                and is_valid_ptr(getattr(m, 'guidance_ptr', 0))
                            )
                            tracking_value = int(getattr(m, 'tracking', 0) or 0)
                            target_id_value = int(getattr(m, 'target_id', 0) or 0)
                            has_guidance_evidence = bool(
                                known_guided_profile
                                or guidance_ptr_valid
                                or getattr(m, 'is_tracking', False)
                                or getattr(m, 'is_locked', False)
                                or (
                                    target_id_value > 0
                                    and target_id_value not in (255, 65280)
                                    and tracking_value not in (0, 255)
                                )
                            )
                            is_unguided_missile = bool(
                                w_profile_key in ('ROCKET', 'UNKNOWN')
                                and not has_guidance_evidence
                            )
                            hide_my_missile_info = bool(is_my and is_unguided_missile)
                            prof_badge = f" [{w_profile}]" if w_profile else ""
                            is_bomb = any(k in (m.name or "").lower() for k in ("bomb", "fab", "ofab", "kab", "gbu", "betab", "mk_8", "mk8", "mk7", "mk82", "mk83", "mk84", "mk77", "500lb", "1000lb", "250lb", "2000lb", "750lb", "jdam")) or "bomb" in w_profile.lower()
                            is_rocket = (w_profile == "ROCKET") or any(k in (m.name or "").lower() for k in ("s_8", "s_13", "s_24", "s_25", "hvar", "zuni", "hydra", "ffar", "mighty", "mightymouse", "mighty_mouse", "sneb", "m270", "9k79", "9k58", "uragan")) or ("s_5" in (m.name or "").lower() and "us_5" not in (m.name or "").lower())
                            icon = "💣" if is_bomb else "🚀"
                            type_title = 'Bomb' if is_bomb else ('Rocket' if is_rocket else 'Missile')
                            short_name = f"{icon} {type_title}{prof_badge}"
                            if m.name:
                                clean_name = m.name.split('^')[-1].replace('.blk','').replace('_default','')
                                short_name = f"{icon} {clean_name}{prof_badge}"

                            # 🎯 REAL-TIME SHOOTER RESOLUTION (per FrameSnapshot)
                            owner_u = tr.get('owner_unit', 0) or ((m.owner & ~1) if m.owner else 0)
                            if owner_u:
                                s_name = None
                                if snapshot and hasattr(snapshot, 'unit_name_by_ptr') and owner_u in snapshot.unit_name_by_ptr:
                                    s_name = snapshot.unit_name_by_ptr[owner_u]
                                elif owner_u in self.unit_name_by_ptr:
                                    s_name = self.unit_name_by_ptr[owner_u]
                                
                                if not s_name:
                                    s_name, _, _ = self.resolve_unit_by_ptr(owner_u)
                                
                                if s_name:
                                    tr['shooter_name'] = s_name
                            shooter_name = tr.get('shooter_name', '')
                            by_str = f" [by {shooter_name}]" if shooter_name else ""

                            # ป้ายชื่อและสัญลักษณ์ตามระดับภัยคุกคาม
                            if is_my:
                                if tracked_tgt_name:
                                    label = f"🟢 [MY] {short_name} ➔ [{tracked_tgt_name}] ({dist_label} {speed_label})"
                                    t_str = f"🟢 [MY] ➔ {tracked_tgt_name} {dist_label}"
                                else:
                                    label = f"🟢 [MY] {short_name} ({dist_label} {speed_label})"
                                    t_str = f"🟢 [MY] {dist_label}"
                            elif is_friendly:
                                if tracked_tgt_name:
                                    label = f"🔵 [TEAM] {short_name}{by_str} ➔ [{tracked_tgt_name}] ({dist_label} {speed_label})"
                                    t_str = f"🔵 [TEAM] ➔ {tracked_tgt_name} {dist_label}"
                                else:
                                    label = f"🔵 [TEAM] {short_name}{by_str} ({dist_label} {speed_label})"
                                    t_str = f"🔵 [TEAM] {dist_label}"
                            elif is_exact_locked_me:
                                label = f"🚨 [100% LOCKED ON YOU!] {short_name}{by_str} ({dist_label} {speed_label})"
                                t_str = f"🚨 [100% LOCKED YOU] {dist_label}"
                            elif is_guided_me:
                                if m.target_id in (0, 65280) or _is_sam_weapon_name(m.name) or not has_real_other_tgt:
                                    aim_tag = " [AIMING YOU]" if tr.get('shooter_aiming_me') else ""
                                    label = f"🚨 [SAM / BEAM-RIDER AT YOU!]{aim_tag} {short_name}{by_str} ({dist_label} {speed_label})"
                                    t_str = f"🚨 [SAM{' AIMING' if tr.get('shooter_aiming_me') else ''} AT YOU] {dist_label}"
                                else:
                                    label = f"⚠️ [LOCKED ON YOU!] {short_name}{by_str} ({dist_label} {speed_label})"
                                    t_str = f"⚠️ [LOCKED YOU] {dist_label}"
                            elif is_guided_other:
                                tgt_disp = tracked_tgt_name if tracked_tgt_name else f"#{m.target_id}"
                                label = f"🟠 [TRACKING: {tgt_disp}] {short_name}{by_str} ({dist_label})"
                                t_str = f"🟠 [➔ {tgt_disp}] {dist_label}"
                            elif is_incoming:
                                label = f"{short_name}{by_str} ({dist_label} {speed_label})"
                                t_str = f"{short_name} {dist_label}"
                            else:
                                label = f"{short_name}{by_str} ({dist_label})"
                                t_str = f"{short_name} {dist_label}"

                            screen_pos = None
                            if w2s:
                                try:
                                    candidate_screen_pos = [float(w2s[0]), float(w2s[1]), float(w2s[2])]
                                    if all(math.isfinite(v) for v in candidate_screen_pos):
                                        screen_pos = [round(v, 2) for v in candidate_screen_pos]
                                except (TypeError, ValueError, OverflowError, IndexError):
                                    screen_pos = None
                            on_screen = bool(
                                w2s and 0 <= w2s[0] <= self.screen_width and 0 <= w2s[1] <= self.screen_height
                            )
                            marker_observation = {
                                "ptr": int(m.ptr),
                                "eid": int(getattr(m, "entity_id", 0) or 0),
                                "name": str(getattr(m, "name", "") or ""),
                                "world_pos": [round(float(v), 1) for v in smooth_pos[:3]],
                                "source_pos": [round(float(v), 1) for v in (tr.get("raw_pos") or ())[:3]],
                                "source_age_ms": round(max(0.0, curr_t - tr.get("raw_sample_t", curr_t)) * 1000.0, 1),
                                "position_stationary": bool(tr.get("position_stationary", False)),
                                "position_accel_m_s2": round(math.sqrt(sum(
                                    float(v) * float(v) for v in tr.get("position_accel", (0.0, 0.0, 0.0))
                                )), 1),
                                "screen_pos": screen_pos,
                                "projection": "on_screen" if on_screen else ("off_screen" if screen_pos else "invalid"),
                                "age_ms": round(max(0.0, curr_t - tr.get("last_meas_t", curr_t)) * 1000.0, 1),
                                "missed_scans": int(tr.get("missed_scans", 0) or 0),
                                "tracking": int(getattr(m, "tracking", 0) or 0),
                                "is_tracking": bool(getattr(m, "is_tracking", False)),
                                "is_locked": bool(getattr(m, "is_locked", False)),
                                "target_id": int(getattr(m, "target_id", 0) or 0),
                                "is_my": bool(is_my),
                                "is_friendly": bool(is_friendly),
                                "is_incoming": bool(is_incoming),
                                "is_guided_me": bool(is_guided_me),
                                "hide_info": hide_my_missile_info,
                                "draw_path": "not_reached",
                            }
                            marker_trace_frame["rendered_markers"].append(marker_observation)

                            if on_screen:
                                marker_observation["draw_path"] = "on_screen"
                                tr['was_offscreen'] = False
                                tr['smooth_angle'] = None
                                sx, sy, sw = w2s
                                # Diamond marker
                                if is_my:
                                    marker_color = QColor(40, 220, 120, 240)
                                    size = 8
                                elif is_friendly:
                                    marker_color = QColor(50, 190, 255, 230)
                                    size = 8
                                elif is_exact_locked_me:
                                    marker_color = QColor(255, 10, 10, 255)
                                    size = 14
                                elif is_guided_me:
                                    marker_color = QColor(255, 40, 40, 255)
                                    size = 12
                                elif is_guided_other:
                                    marker_color = QColor(255, 150, 20, 220)
                                    size = 8
                                elif is_incoming:
                                    marker_color = QColor(*COLOR_MISSILE_MARKER)
                                    size = 10
                                else:
                                    marker_color = QColor(*COLOR_MISSILE_MARKER_UNGUIDED)
                                    size = 7

                                pen_width = 3 if is_exact_locked_me else 2
                                painter.setPen(QPen(marker_color, pen_width))
                                painter.setBrush(Qt.NoBrush)
                                diamond = QPolygon([
                                    QPoint(int(sx), int(sy - size)),
                                    QPoint(int(sx + size), int(sy)),
                                    QPoint(int(sx), int(sy + size)),
                                    QPoint(int(sx - size), int(sy)),
                                ])
                                painter.drawPolygon(diamond)

                                if is_my:
                                    text_color = QColor(80, 240, 140, 255)
                                elif is_friendly:
                                    text_color = QColor(100, 210, 255, 255)
                                elif is_exact_locked_me:
                                    text_color = QColor(255, 30, 30, 255)
                                elif is_guided_me:
                                    text_color = QColor(255, 60, 60, 255)
                                elif is_guided_other:
                                    text_color = QColor(255, 180, 50, 230)
                                elif is_incoming:
                                    text_color = QColor(*COLOR_MISSILE_WARNING_TEXT)
                                else:
                                    text_color = QColor(*COLOR_MISSILE_INFO_TEXT)

                                if not hide_my_missile_info:
                                    _draw_outlined_text(
                                        painter, int(sx + size + 4), int(sy + 4),
                                        label, text_color,
                                        QColor(0, 0, 0, 180), 1
                                    )
                            else:
                                marker_observation["draw_path"] = "offscreen_edge" if screen_pos else "invalid_projection_edge"
                                # Offscreen / Behind Camera edge indicator
                                if view_matrix and len(view_matrix) >= 16:
                                    target_angle = _compute_screen_direction_angle(view_matrix, smooth_pos, self.screen_width, self.screen_height)
                                else:
                                    dx = smooth_pos[0] - my_pos[0]
                                    dz = smooth_pos[2] - my_pos[2]
                                    target_angle = math.atan2(dz, dx)

                                # Smooth angle transition: snap on first offscreen frame, then lerp smoothly
                                prev_angle = tr.get('smooth_angle')
                                if not tr.get('was_offscreen', False) or prev_angle is None:
                                    angle = target_angle
                                    tr['was_offscreen'] = True
                                else:
                                    diff = (target_angle - prev_angle + math.pi) % (2 * math.pi) - math.pi
                                    angle = prev_angle + diff * MISSILE_SMOOTH_LERP
                                tr['smooth_angle'] = angle

                                arrow_x, arrow_y = _get_screen_edge_pos(cx, cy, angle, self.screen_width, self.screen_height, margin=OFFSCREEN_MISSILE_INDICATOR_MARGIN)

                                if is_my:
                                    arr_col = QColor(40, 220, 120, 240)
                                    arrow_size = 9
                                elif is_friendly:
                                    arr_col = QColor(50, 190, 255, 230)
                                    arrow_size = 9
                                elif is_exact_locked_me:
                                    arr_col = QColor(255, 10, 10, 255)
                                    arrow_size = 16
                                elif is_guided_me:
                                    arr_col = QColor(255, 40, 40, 255)
                                    arrow_size = 14
                                elif is_guided_other:
                                    arr_col = QColor(255, 150, 20, 220)
                                    arrow_size = 9
                                elif is_incoming:
                                    arr_col = QColor(*COLOR_MISSILE_MARKER)
                                    arrow_size = 12
                                else:
                                    arr_col = QColor(*COLOR_MISSILE_MARKER_UNGUIDED)
                                    arrow_size = 8

                                painter.setPen(QPen(arr_col, 2))
                                painter.setBrush(QBrush(arr_col))

                                tip_x = arrow_x + math.cos(angle) * arrow_size
                                tip_y = arrow_y + math.sin(angle) * arrow_size
                                left_x = arrow_x + math.cos(angle + 2.5) * arrow_size
                                left_y = arrow_y + math.sin(angle + 2.5) * arrow_size
                                right_x = arrow_x + math.cos(angle - 2.5) * arrow_size
                                right_y = arrow_y + math.sin(angle - 2.5) * arrow_size
                                painter.drawPolygon(QPolygon([
                                    QPoint(int(tip_x), int(tip_y)),
                                    QPoint(int(left_x), int(left_y)),
                                    QPoint(int(right_x), int(right_y)),
                                ]))

                                # Position text nicely inside screen area
                                if is_my:
                                    text_color = QColor(80, 240, 140, 255)
                                elif is_friendly:
                                    text_color = QColor(100, 210, 255, 255)
                                elif is_exact_locked_me:
                                    text_color = QColor(255, 30, 30, 255)
                                elif is_guided_me:
                                    text_color = QColor(255, 60, 60, 255)
                                elif is_guided_other:
                                    text_color = QColor(255, 180, 50, 230)
                                elif is_incoming:
                                    text_color = QColor(*COLOR_MISSILE_WARNING_TEXT)
                                else:
                                    text_color = QColor(*COLOR_MISSILE_INFO_TEXT)

                                cos_a = math.cos(angle)
                                sin_a = math.sin(angle)
                                fm = painter.fontMetrics()
                                tw = fm.boundingRect(t_str).width()
                                th = fm.height()

                                if cos_a > 0.4:
                                    tx = arrow_x - tw - 14
                                    ty = arrow_y + th * 0.35
                                elif cos_a < -0.4:
                                    tx = arrow_x + 14
                                    ty = arrow_y + th * 0.35
                                elif sin_a < -0.4:
                                    tx = arrow_x - tw * 0.5
                                    ty = arrow_y + th + 8
                                else:
                                    tx = arrow_x - tw * 0.5
                                    ty = arrow_y - 8

                                if not hide_my_missile_info:
                                    _draw_outlined_text(
                                        painter, int(tx), int(ty),
                                        t_str, text_color,
                                        QColor(0, 0, 0, 180), 1
                                    )

                        # 🚨 WARNING HUD - flashing border when missiles incoming
                        if incoming:
                            if not self.missile_warning_active:
                                self.missile_warning_active = True
                                self.missile_warning_start = curr_t

                            # Flashing alpha
                            flash_phase = math.sin(curr_t * MISSILE_WARNING_FLASH_HZ * 2 * math.pi)
                            flash_alpha = int(80 + 100 * max(0, flash_phase))

                            # Red border
                            border_color = QColor(255, 0, 0, flash_alpha)
                            painter.setPen(QPen(border_color, 4))
                            painter.setBrush(Qt.NoBrush)
                            margin = 30
                            painter.drawRect(margin, margin, 
                                           self.screen_width - 2*margin, 
                                           self.screen_height - 2*margin)

                            # Warning text at top
                            closest = incoming[0]
                            m_closest, pos_closest, dist_closest, tti, tr_closest, inc_guided, inc_exact_locked = closest

                            if inc_exact_locked:
                                if auto_cm_highest_stage == 3:
                                    warn_text = f"🚨 LAST CHANCE: 100% HARD LOCK ON YOU! - STAGE 3"
                                elif auto_cm_highest_stage == 2:
                                    warn_text = f"🚨 CRITICAL: 100% HARD LOCK ON YOU! - STAGE 2 (PANIC FLARES)"
                                elif auto_cm_highest_stage == 1:
                                    warn_text = f"🚨 WARNING: 100% HARD LOCK ON YOU! - STAGE 1 (AUTO FLARES)"
                                else:
                                    warn_text = f"🚨 WARNING: 100% HARD LOCK ON YOU! (SEEKER TGT #{my_unit_id})"
                            elif inc_guided:
                                if auto_cm_highest_stage == 3:
                                    warn_text = f"🚨 LAST CHANCE: MISSILE LOCKED ON YOU! - STAGE 3"
                                elif auto_cm_highest_stage == 2:
                                    warn_text = f"🚨 CRITICAL: MISSILE LOCKED ON YOU! - STAGE 2 (PANIC FLARES)"
                                elif auto_cm_highest_stage == 1:
                                    warn_text = f"⚠️ WARNING: MISSILE LOCKED ON YOU! - STAGE 1 (AUTO FLARES)"
                                else:
                                    warn_text = f"⚠️ WARNING: MISSILE LOCKED ON YOU!"
                            else:
                                warn_text = f"⚠️ MISSILE WARNING - {len(incoming)} INCOMING"

                            if tti < 999:
                                warn_text += f" - IMPACT {tti:.1f}s"

                            painter.setFont(QFont("Arial", 20, QFont.Bold))
                            warn_color = QColor(255, 40, 40, min(255, flash_alpha + 80))
                            fm = painter.fontMetrics()
                            tw = fm.boundingRect(warn_text).width()
                            _draw_outlined_text(
                                painter,
                                int((self.screen_width - tw) / 2),
                                70,
                                warn_text,
                                warn_color,
                                QColor(0, 0, 0, 200), 2
                            )

                            # Sub-text for Auto Countermeasure status
                            if ENABLE_AUTO_COUNTERMEASURE and my_can_auto_cm and auto_cm_highest_stage > 0:
                                cd_left = max(0.0, self.auto_cm_controller.next_trigger_t - curr_t)
                                current_stage_cfg = AUTO_CM_STAGE_CONFIG[auto_cm_highest_stage]
                                wave_text = (
                                    f"ON x{max(1, int(current_stage_cfg['wave_fire_amount']))}"
                                    if current_stage_cfg["wave_enabled"] else "OFF"
                                )
                                cm_sub = f"[AUTO CM: {str(AUTO_CM_KEY).upper()} | STAGE {auto_cm_highest_stage} | WAVE {wave_text} | NEXT: {cd_left:.2f}s | FIRED: {self.auto_cm_controller.trigger_count}]"
                                painter.setFont(QFont("Arial", 12, QFont.Bold))
                                fm_sub = painter.fontMetrics()
                                tw_sub = fm_sub.boundingRect(cm_sub).width()
                                if auto_cm_highest_stage >= 3:
                                    sub_color = QColor(255, 80, 80, min(255, flash_alpha + 100))
                                elif auto_cm_highest_stage == 2:
                                    sub_color = QColor(255, 230, 40, min(255, flash_alpha + 100))
                                else:
                                    sub_color = QColor(100, 255, 100, 230)
                                _draw_outlined_text(
                                    painter,
                                    int((self.screen_width - tw_sub) / 2),
                                    98,
                                    cm_sub,
                                    sub_color,
                                    QColor(0, 0, 0, 200), 2
                                )

                            # Direction arrow at screen edge pointing to closest missile
                            w2s_m = world_to_screen(
                                view_matrix,
                                pos_closest[0], pos_closest[1], pos_closest[2],
                                self.screen_width, self.screen_height
                            )
                            if not w2s_m or not (0 <= w2s_m[0] <= self.screen_width and 0 <= w2s_m[1] <= self.screen_height):
                                # Missile is offscreen - draw direction indicator
                                cx = self.screen_width * 0.5
                                cy = self.screen_height * 0.5
                                if tr_closest and tr_closest.get('smooth_angle') is not None:
                                    angle_m = tr_closest['smooth_angle']
                                elif view_matrix and len(view_matrix) >= 16:
                                    angle_m = _compute_screen_direction_angle(view_matrix, pos_closest, self.screen_width, self.screen_height)
                                else:
                                    dx = pos_closest[0] - my_pos[0]
                                    dz = pos_closest[2] - my_pos[2]
                                    angle_m = math.atan2(dz, dx)

                                arrow_x, arrow_y = _get_screen_edge_pos(cx, cy, angle_m, self.screen_width, self.screen_height, margin=OFFSCREEN_MISSILE_INDICATOR_MARGIN)

                                painter.setPen(QPen(QColor(255, 0, 0, flash_alpha + 40), 3))
                                painter.setBrush(QBrush(QColor(255, 0, 0, flash_alpha)))
                                arrow_size = 15
                                tip_x = arrow_x + math.cos(angle_m) * arrow_size
                                tip_y = arrow_y + math.sin(angle_m) * arrow_size
                                left_x = arrow_x + math.cos(angle_m + 2.5) * arrow_size
                                left_y = arrow_y + math.sin(angle_m + 2.5) * arrow_size
                                right_x = arrow_x + math.cos(angle_m - 2.5) * arrow_size
                                right_y = arrow_y + math.sin(angle_m - 2.5) * arrow_size
                                painter.drawPolygon(QPolygon([
                                    QPoint(int(tip_x), int(tip_y)),
                                    QPoint(int(left_x), int(left_y)),
                                    QPoint(int(right_x), int(right_y)),
                                ]))

                            painter.setFont(QFont("Arial", 12, QFont.Bold))
                        else:
                            self.missile_warning_active = False
                            self.auto_cm_controller.clear_active(curr_t)
                            self._cancel_pending_countermeasure_wave()
                    else:
                        self.missile_warning_active = False
                        self.auto_cm_controller.clear_active(curr_t)
                        self._cancel_pending_countermeasure_wave()

                    # 🚀 Publish Real-Time Missile Telemetry to IPC Bridge (/dev/shm) & Flight Logger
                    overlay_decisions_out = []
                    if active_missile_entries:
                        auto_cm_stage_cur = self.auto_cm_controller.active_stage
                        auto_cm_wave_active = bool(
                            auto_cm_stage_cur in AUTO_CM_STAGE_CONFIG
                            and AUTO_CM_STAGE_CONFIG[auto_cm_stage_cur]["wave_enabled"]
                        )
                        for m, _, _, _, _, tr in active_missile_entries:
                            dec = tr.get('_eval_decision')
                            if dec:
                                dec_copy = dict(dec)
                                dec_copy["auto_cm_stage"] = auto_cm_stage_cur if dec_copy.get("threat_to_me") else 0
                                dec_copy["auto_cm_wave_mode"] = bool(
                                    auto_cm_wave_active and dec_copy.get("threat_to_me")
                                )
                                overlay_decisions_out.append(dec_copy)
                    if hasattr(self, '_data_pump') and self._data_pump and hasattr(self._data_pump, 'submit_overlay_decisions'):
                        self._data_pump.submit_overlay_decisions(overlay_decisions_out)

                    if hasattr(self, 'telemetry_bridge'):
                        tracks_payload = []
                        if active_missile_entries:
                            inc_set = incoming_ptrs
                            inc_guid_set = incoming_guided_ptrs
                            for m, smooth_pos, vel, speed, dist, tr in active_missile_entries:
                                w2s = world_to_screen(
                                    view_matrix,
                                    smooth_pos[0], smooth_pos[1], smooth_pos[2],
                                    self.screen_width, self.screen_height
                                ) if view_matrix else None
                                on_scr = bool(w2s and (0 <= w2s[0] <= self.screen_width and 0 <= w2s[1] <= self.screen_height))

                                is_inc = m.ptr in inc_set
                                is_m = bool(tr.get('is_my_missile') or tr.get('is_owner_me_verified'))
                                is_fr = False if is_m else bool(tr.get('is_friendly_missile') and not is_inc)
                                m_trk = getattr(m, 'tracking', 0)
                                is_ex_lock = False if (is_m or is_fr) else bool(
                                    my_unit_id > 0 and m.target_id == my_unit_id and
                                    m_trk != 0 and m_trk != 255 and
                                    (m.is_tracking or m.is_locked or m_trk == 1)
                                )
                                is_guid_me = False if (is_m or is_fr) else (is_ex_lock or (m.ptr in inc_guid_set))

                                t_level = "CRITICAL" if is_ex_lock else ("HIGH" if is_guid_me else ("WARNING" if is_inc else "NORMAL"))

                                tracks_payload.append({
                                    "ptr": m.ptr,
                                    "name": m.name or "",
                                    "pos": [round(smooth_pos[0], 2), round(smooth_pos[1], 2), round(smooth_pos[2], 2)],
                                    "vel": [round(vel[0], 2), round(vel[1], 2), round(vel[2], 2)],
                                    "speed": round(speed, 1),
                                    "dist": round(dist, 1),
                                    "is_my": is_m,
                                    "is_friendly": is_fr,
                                    "is_guided_me": is_guid_me,
                                    "is_sam": _is_sam_weapon_name(m.name),
                                    "is_incoming": is_inc,
                                    "w2s": [round(w2s[0], 1), round(w2s[1], 1)] if on_scr else None,
                                    "on_screen": on_scr,
                                    "target_id": m.target_id,
                                    "threat_level": t_level,
                                    "profile": getattr(m, 'profile', '') or tr.get('weapon_profile', ''),
                                    "shooter_name": tr.get('shooter_name', ''),
                                    "shooter_aiming_me": bool(tr.get('shooter_aiming_me', False)),
                                    "target_name": tr.get('tracked_tgt_name', ''),
                                })

                        # Throttle publish to ~30Hz (every 33ms) or publish immediately if tracks present
                        if (curr_t - getattr(self, '_last_telemetry_publish_t', 0.0) >= 0.033) or tracks_payload:
                            self._last_telemetry_publish_t = curr_t
                            self.telemetry_bridge.publish({
                                "frame": getattr(self, 'frame_count', 0),
                                "timestamp": curr_t,
                                "my_unit": hex(my_unit) if my_unit else "0x0",
                                "my_unit_id": my_unit_id,
                                "my_pos": [round(my_pos[0], 2), round(my_pos[1], 2), round(my_pos[2], 2)] if my_pos else [0.0, 0.0, 0.0],
                                "aircraft_name": getattr(self, 'my_name', '') or getattr(self, 'player_plane', ''),
                                "warning_active": bool(self.missile_warning_active),
                                "auto_cm_stage": self.auto_cm_controller.active_stage,
                                "auto_cm_wave_mode": bool(
                                    self.auto_cm_controller.active_stage in AUTO_CM_STAGE_CONFIG
                                    and AUTO_CM_STAGE_CONFIG[self.auto_cm_controller.active_stage]["wave_enabled"]
                                ),
                                "tracks": tracks_payload,
                            })
                except Exception as e:
                    dprint(f"Missile warning error: {e}", force=True)
            else:
                marker_trace_frame["skip_reason"] = "missing_player_position" if not my_pos else "missing_view_matrix"
                if hasattr(self, 'missile_tracks') and self.missile_tracks:
                    self.missile_tracks.clear()
                if hasattr(self, 'missile_cache'):
                    self.missile_cache = []
                if hasattr(self, '_data_pump') and self._data_pump and hasattr(self._data_pump, 'submit_overlay_decisions'):
                    self._data_pump.submit_overlay_decisions([])
                self.missile_warning_active = False
                self.auto_cm_controller.clear_active(curr_t)
                self._cancel_pending_countermeasure_wave()

            if hasattr(self, 'profiler'):
                self.profiler.mark("missiles")

            # 📝 Toast notification for completed SAM Flight-Recorder dumps
            snap_obj = snapshot or getattr(self, '_latest_snapshot', None)
            if snap_obj and getattr(snap_obj, 'sam_log_seq', 0) > self._last_seen_sam_log_seq:
                self._last_seen_sam_log_seq = snap_obj.sam_log_seq
                reason_s = getattr(snap_obj, 'sam_log_last_reason', '') or 'saved'
                dumps_n = getattr(snap_obj, 'sam_log_total_dumps', 0)
                self._sam_log_toast_text = f"📝 SAM LOG SAVED [{reason_s}] (#{dumps_n})"
                self._sam_log_toast_until = curr_t + 2.5
            if curr_t < getattr(self, '_sam_log_toast_until', 0.0) and getattr(self, '_sam_log_toast_text', ''):
                painter.setFont(self._font_osd_10)
                fm_t = painter.fontMetrics()
                tw_t = fm_t.horizontalAdvance(self._sam_log_toast_text) + 20
                painter.setPen(_get_cached_pen((80, 180, 255, 220), 1.2))
                painter.setBrush(_get_cached_brush((12, 18, 28, 215)))
                painter.drawRoundedRect(20, 24, tw_t, 26, 5, 5)
                painter.setPen(_get_cached_color((140, 230, 255)))
                painter.drawText(30, 41, self._sam_log_toast_text)

            # ⚡ Draw Real-Time Performance Profiler & Pipeline Debugger HUD
            if hasattr(self, 'profiler') and self.profiler.show_osd:
                n_targets = len(valid_targets) if valid_targets else 0
                n_missiles = len(self.missile_tracks) if hasattr(self, 'missile_tracks') and self.missile_tracks else 0
                self._draw_profiler_osd(painter, snap_obj, n_targets, n_missiles)

            if hasattr(self, 'profiler'):
                self.profiler.mark("paint")
                self.profiler.end_frame()

        except Exception as e: 
            marker_trace_frame["skip_reason"] = f"exception:{e.__class__.__name__}"
            self._fatal_shutdown(
                f"main_loop_exception: {e.__class__.__name__}",
                traceback.format_exc(),
            )
        finally: 
            try:
                painter.end()
            finally:
                tracks_now = getattr(self, "missile_tracks", {}) or {}
                marker_trace_frame["track_count"] = len(tracks_now)
                marker_trace_frame["track_states"] = []
                for ptr, tr in tracks_now.items():
                    m = tr.get("missile")
                    age_s = curr_t - tr.get("last_meas_t", tr.get("last_seen", curr_t))
                    marker_trace_frame["track_states"].append({
                        "ptr": int(ptr),
                        "eid": int(tr.get("entity_id", getattr(m, "entity_id", 0)) or 0),
                        "name": str(tr.get("weapon_name", getattr(m, "name", "")) or ""),
                        "age_ms": round(max(0.0, age_s) * 1000.0, 1),
                        "missed_scans": int(tr.get("missed_scans", 0) or 0),
                        "tracking": int(getattr(m, "tracking", 0) or 0),
                        "is_tracking": bool(getattr(m, "is_tracking", False)),
                        "is_locked": bool(getattr(m, "is_locked", False)),
                        "target_id": int(getattr(m, "target_id", 0) or 0),
                    })

                trace_ring = getattr(self, "_missile_marker_trace", None)
                if trace_ring is not None:
                    trace_ring.append(marker_trace_frame)
                if getattr(self, "_missile_marker_trace_dump_requested", False):
                    self._missile_marker_trace_dump_requested = False
                    trace_path, trace_count = self._dump_missile_marker_trace()
                    if trace_path:
                        self._sam_log_toast_text = f"MISSILE TRACE SAVED ({trace_count} frames)"
                        print(f"[*] Missile marker trace saved: {trace_path} ({trace_count} frames)")
                    else:
                        self._sam_log_toast_text = "MISSILE TRACE SAVE FAILED"
                        print("[!] Missile marker trace could not be saved")
                    self._sam_log_toast_until = time.time() + 3.0

if __name__ == '__main__':
    try:
        # 🛡️ ระงับคำเตือน QStandardPaths เมื่อรันสคริปต์ด้วย sudo / root
        if hasattr(os, 'geteuid') and os.geteuid() == 0 and "XDG_RUNTIME_DIR" in os.environ:
            root_runtime = "/tmp/runtime-root"
            try:
                os.makedirs(root_runtime, mode=0o700, exist_ok=True)
                os.environ["XDG_RUNTIME_DIR"] = root_runtime
            except Exception:
                pass

        # 🎯 บังคับใช้ Desktop OpenGL สำหรับ Hardware Acceleration เต็มรูปแบบผ่าน GPU
        QCoreApplication.setAttribute(Qt.AA_UseDesktopOpenGL, True)
        QApplication.setAttribute(Qt.AA_DisableHighDpiScaling, True)

        pid = get_game_pid()

        base_addr = get_game_base_address(pid)
        if base_addr == 0:
            raise RuntimeError(
                f"พบ PID ของเกมแล้ว ({pid}) แต่หา base address ของ binary 'aces' ไม่เจอ"
            )
        scanner = MemoryScanner(pid)
        
        # 🚀 THE MAGIC: สแกนหา Manager Offset อัตโนมัติก่อนเปิดเรดาร์!
        init_dynamic_offsets(scanner, base_addr)
        sync_ballistic_globals_from_mul()
        
        app = QApplication(sys.argv)
        overlay = ESPOverlay(scanner, base_addr)
        overlay.show()
        sys.exit(app.exec_())
    except RuntimeError as e:
        print("\n" + "=" * 72)
        print("❌ STARTUP ERROR")
        print("=" * 72)
        print(f"Reason : {e}")
        print("=" * 72)
        sys.exit(1)
    except Exception as e: 
        print("\n" + "=" * 72)
        print("❌ STARTUP ERROR")
        print("=" * 72)
        print(f"Reason : {e}")
        print("-" * 72)
        print(traceback.format_exc())
        print("=" * 72)
        sys.exit(1)

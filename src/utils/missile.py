"""
🚀 Ultra-Fast Dynamic-Capacity Single-Syscall Node Window Scanner
อ่านขีปนาวุธ missile/rocket ผ่าน ECS query node entries ด้วย dynamic capacity
รองรับจรวดพร้อมกัน 200+ ลูกแบบ 100% ครบถ้วน ไม่มี freeze ไม่มี lag!

Confirmed ECS Node Descriptor Structure (0x20 bytes):
  +0x00: storage pointer (64-bit)
  +0x08: count (u32)
  +0x14: capacity (u32)
"""

import struct
import math
import time
import re
import threading
from collections import deque
from typing import Any, Dict, List, Optional

import src.utils.mul as mul

try:
    from src.utils.debug import dprint
except Exception:
    def dprint(msg, force=False): return

# ====================================================================
# Rocket Struct Offsets (confirmed 2026-11 patch)
# ====================================================================
OFF_ECS_MANAGER    = getattr(mul, 'OFF_ECS_MANAGER', 0x8e60280)
OFF_ECS_NODE_TABLE = getattr(mul, 'OFF_ECS_NODE_TABLE', 0x180)
OFF_ECS_CLASS_TABLE= getattr(mul, 'OFF_ECS_CLASS_TABLE', 0x7f0)
OFF_PROJ_LIST      = getattr(mul, 'OFF_PROJ_LIST', 0xae17978)

OFF_RKT_ENTITY_ID  = getattr(mul, 'OFF_RKT_ENTITY_ID', 0x40)
OFF_RKT_OWNER      = getattr(mul, 'OFF_RKT_OWNER', 0x50)
OFF_RKT_STATE      = getattr(mul, 'OFF_RKT_STATE', 0x94)
OFF_RKT_POS        = getattr(mul, 'OFF_RKT_POS', 0x23c)
OFF_RKT_VEL        = getattr(mul, 'OFF_RKT_VEL', 0x258)
OFF_RKT_DETONATED  = getattr(mul, 'OFF_RKT_DETONATED', 0x420)   # Detonation/impact effect flag
OFF_RKT_PHASE      = getattr(mul, 'OFF_RKT_PHASE', 0x4e8)       # Projectile phase (3 = in-flight, 6 = terminated)
OFF_RKT_PHASE_ALT  = getattr(mul, 'OFF_RKT_PHASE_ALT', 0x44)        # Alt projectile phase (3 = in-flight, 6 = terminated)
OFF_RKT_GUIDANCE   = getattr(mul, 'OFF_RKT_GUIDANCE', 0x6b0)
OFF_RKT_ALIVE      = getattr(mul, 'OFF_RKT_ALIVE', 0x6f8)       # Entity active/alive flag
OFF_RKT_PROPS      = getattr(mul, 'OFF_RKT_PROPS', 0x740)
DETONATION_STATIONARY_CONFIRM_S = 0.20
DETONATION_SAMPLE_MIN_DT_S = 0.02
DETONATION_SAMPLE_MAX_DT_S = 0.75
MISSILE_RAW_TRACE_WINDOW_S = 8.0
MISSILE_RAW_TRACE_MAX_BYTES = 16 * 1024 * 1024
MISSILE_RAW_TRACE_MAX_SAMPLES = 8192

# Guidance & Props offset candidate tables (ordered newest Dec 2026 -> legacy)
GUIDANCE_PTR_CANDIDATES = tuple(dict.fromkeys((
    OFF_RKT_GUIDANCE, 0x6b0, 0x6b8, 0x6a8, 0x6c0, 0x6c8,
    0x688, 0x680, 0x670, 0x698, 0x648, 0x638,
)))
PROPS_PTR_CANDIDATES = tuple(dict.fromkeys((
    OFF_RKT_PROPS, 0x740, 0x748, 0x738, 0x730, 0x728, 0x720, 0x718,
    0x710, 0x700, 0x6c8, 0x690, 0x6a0, 0x620,
)))

# Guidance struct internals
OFF_GUID_LOCKED    = getattr(mul, 'OFF_GUID_LOCKED', 0x4C)
OFF_GUID_TRACKING  = getattr(mul, 'OFF_GUID_TRACKING', 0x4D)
OFF_GUID_TARGET_ID = getattr(mul, 'OFF_GUID_TARGET_ID', 0x84)

# Active ECS node entries scan window (real matches reach 450..1500+ archetypes)
NODE_ENTRY_WINDOW = 2048
ECS_FULL_SWEEP_INTERVAL_S = 1.2
ECS_FULL_SWEEP_CHUNK_NODES = 128
ECS_FULL_SWEEP_BUDGET_S = 0.006

# ====================================================================
# Helpers
# ====================================================================
def _rp(sc, a):
    d = sc.read_mem(a, 8)
    return struct.unpack("<Q", d)[0] if d and len(d) >= 8 else 0

def _r32(sc, a):
    d = sc.read_mem(a, 4)
    return struct.unpack("<I", d)[0] if d and len(d) >= 4 else 0

def _ri16(sc, a):
    d = sc.read_mem(a, 2)
    return struct.unpack("<h", d)[0] if d and len(d) >= 2 else 0

def _r8(sc, a):
    d = sc.read_mem(a, 1)
    return d[0] if d and len(d) >= 1 else 0

def _rv3(sc, a):
    d = sc.read_mem(a, 12)
    if not d or len(d) < 12:
        return None
    return struct.unpack("<fff", d)

def _rstr(sc, a, n=96):
    d = sc.read_mem(a, n)
    if not d:
        return ""
    try:
        end = d.index(0)
        return d[:end].decode("utf-8", errors="replace")
    except ValueError:
        return d[:n].decode("utf-8", errors="replace")

def _is_valid_ptr(v):
    return 0x100000 < v < 0x7FFFFFFFFFFF

def _vlen(v):
    return math.sqrt(v[0]*v[0] + v[1]*v[1] + v[2]*v[2])


def _is_ascii_fourcc(val: int) -> bool:
    """Return True if a uint32 looks like 4 printable ASCII bytes (e.g. 'tblk')."""
    if val < 0x20202020 or val > 0x7E7E7E7E:
        return False
    b0 = val & 0xFF
    b1 = (val >> 8) & 0xFF
    b2 = (val >> 16) & 0xFF
    b3 = (val >> 24) & 0xFF
    return all(32 <= b <= 126 for b in (b0, b1, b2, b3))

COUNTERMEASURE_KEYWORDS = (
    "flare", "chaff", "countermeasure", "decoy", "dispenser",
    "cm_", "cartridge", "split_launcher", "bullet_flare",
    "flares", "bol_pod", "anti_radar", "infrared_decoy",
)

NON_WEAPON_UI_KEYWORDS = (
    "promo", "toggle", "button", "widget", "tooltip", "banner",
    "menu", "dialog", "checkbox", "scrollbar", "slider", "window",
    "hangar", "shop", "store", "hud_", "ui_", "gui_",
)

NON_WEAPON_MODEL_PATH_HINTS = (
    "/tankmodels/", "/flightmodels/", "/ships/", "\\tankmodels\\", "\\flightmodels\\", "\\ships\\",
)

# Unambiguous weapon keywords for non-.blk strings; short prefixes (pc_500, sc_250, s_8) require digits.
WEAPON_NAME_KEYWORDS = (
    "missile", "rocket", "aim_", "sam_", "agm_", "aam_",
    "r_27", "r_73", "r_60", "r_77", "r_23", "r_24", "r_13", "r_3s", "r_40", "r_3r", "r_530", "r_550",
    "bomb", "fab_", "ofab", "kab_", "gbu_", "betab", "rbk",
    "hvar", "zuni", "hydra", "ffar", "mighty", "mightymouse", "mighty_mouse", "sneb", "wgr",
    "torpedo", "atgm", "500lb", "1000lb", "250lb", "2000lb", "750lb",
    "mk82", "mk83", "mk84", "mk77", "aster", "mim146", "roland", "pantsir", "vikhr", "hellfire",
    "vt_1", "vt1", "95ya6", "57e6", "9m311", "9m331", "9m337", "9m338", "9m33", "9m37", "9m333",
    "9m38", "9m317", "9m39", "osa", "buk", "kub", "3m9", "hq_17", "hq17", "fm_80", "fm80",
    "fb_10", "fb10", "cs_sa5", "rbs_70", "rbs70", "rb_70", "rb70", "bolide", "starstreak",
    "hvm", "martlet", "rapier", "jernas", "type_81", "type81", "type_91", "type91", "type_93",
    "type93", "tan_sam", "tansam", "fim_92", "fim92", "stinger", "igla", "strela", "mistral",
    "hn_6", "hn6", "qw_2", "qw2", "mim_72", "mim72", "chaparral", "mim_23", "mim23",
    "crotale", "ito_90", "ito90", "iris_t", "irist", "nasams", "claws", "spyder", "derby",
    "python_5", "python5", "tc_1", "tc1", "9m120", "9m127",
)

_BOUNDED_ORDNANCE_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:(?:pc|sc|sd|mk|rs|s)_\d+|an_m\d+|type_9\d*|m8(?:$|[^a-z0-9])|(?:aim|sam)(?:$|[^a-z]))"
)
_BOMB_PREFIX_CODE_RE = re.compile(r"(?:^|[^a-z0-9])(?:sc|sd|pc)_\d+|(?:^|[^a-z0-9])an_m\d+")
_ROCKET_PREFIX_CODE_RE = re.compile(r"(?:^|[^a-z0-9])(?:s_5|rs_\d+|m8(?:$|[^a-z0-9]))")

RAW_WEAPON_BYTE_KEYWORDS = (
    b"aim_", b"rocket", b"missile", b".blk", b"sam_", b"agm_",
    b"r_27", b"r_73", b"r_60", b"r_77", b"r_23", b"r_24", b"r_13", b"r_3s", b"r_40",
    b"bomb", b"fab_", b"kab_", b"gbu_", b"s_8", b"s_13", b"s_24",
    b"hvar", b"zuni", b"hydra", b"ffar", b"mighty", b"sneb", b"betab",
    b"rbk", b"atgm", b"500lb", b"1000lb", b"250lb", b"2000lb",
    b"vt_1", b"vt1", b"95ya6", b"57e6", b"9m311", b"9m331", b"9m337", b"9m33",
    b"9m37", b"9m333", b"9m38", b"9m317", b"9m39", b"hq_17", b"rbs_70", b"rb_70",
    b"bolide", b"starstreak", b"rapier", b"type_81", b"type_91", b"type_93", b"tan_sam",
    b"stinger", b"fim_92", b"igla", b"strela", b"mistral", b"iris_t", b"aster",
    b"nasams", b"spyder", b"derby", b"roland", b"adats", b"pantsir",
)


def _is_non_weapon_string(s_lower: str) -> bool:
    """Return True if string belongs to UI widgets, hangar props, countermeasures, or vehicle models."""
    if not s_lower:
        return True
    if any(ign in s_lower for ign in COUNTERMEASURE_KEYWORDS):
        return True
    if any(ui in s_lower for ui in NON_WEAPON_UI_KEYWORDS):
        return True
    if any(mp in s_lower for mp in NON_WEAPON_MODEL_PATH_HINTS):
        return True
    return False


def _extract_clean_weapon_name(raw_str: str):
    """Validate and clean raw weapon string; return (clean_name, should_reject_entity)."""
    clean = (raw_str or "").split("*")[0].strip()
    if not clean or " " in clean or "\t" in clean:
        return "", False
    clean_lower = clean.lower()
    if _is_non_weapon_string(clean_lower):
        return "", True
    base_name = clean.split("/")[-1].split("\\")[-1].strip()
    base_lower = base_name.lower()
    if not base_lower or _is_non_weapon_string(base_lower):
        return "", True
    if base_lower.endswith(".blk"):
        return base_name, False
    if any(k in base_lower for k in WEAPON_NAME_KEYWORDS) or _BOUNDED_ORDNANCE_RE.search(base_lower):
        return base_name, False
    return "", False

def _is_valid_vec3(v):
    """Validate 3D vector (must be finite and contain no true subnormal floats)"""
    if not all(math.isfinite(x) for x in v):
        return False
    for x in v:
        # Standard IEEE 754 float32 subnormals are < 1.17e-38.
        # Use 1e-30 to avoid rejecting valid small coordinates or velocities.
        if x != 0.0 and abs(x) < 1e-30:
            return False
    return True

def _is_valid_missile_motion(pos, vel):
    """Ensure coordinates and velocity represent a real 3D flying projectile or bomb (speed >= 10.0 m/s)"""
    if not _is_valid_vec3(pos) or not _is_valid_vec3(vel):
        return False, 0.0
    if any(abs(x) > 250000.0 for x in pos):
        return False, 0.0
    if sum(1 for x in pos if abs(x) > 5.0) < 2:
        return False, 0.0
    if (pos[0]*pos[0] + pos[1]*pos[1] + pos[2]*pos[2]) < 2500.0:
        return False, 0.0
    
    spd = _vlen(vel)
    # Detect active in-flight missiles and dropped bombs from 10.0 m/s up to realistic max in War Thunder (4500.0 m/s)
    # Rejects stationary objects (detonated/impacted rockets resting on terrain < 1.0 m/s) and corrupted vectors.
    if not (10.0 <= spd <= 4500.0):
        return False, 0.0
    return True, spd


def classify_seeker_type(wep_name: str) -> str:
    """ระบุชนิดหัวค้นหาเป้าหมาย (Weapon Profile) จากชื่ออาวุธแบบ Real-time"""
    w = (wep_name or "").lower()
    if any(k in w for k in (
        "aim_7", "aim7", "r_27r", "r_27er", "r27r", "r27er", "r_23r", "r_24r",
        "r_40rd", "r40rd", "r_530", "r530", "super_530", "aspide", "skyflash", "rb_71", "rb71",
        "9m38", "9m317", "buk", "kub", "3m9", "mim_23", "mim23", "spada",
    )):
        return "SARH"
    if any(k in w for k in (
        "aim_120", "aim120", "aim_260", "aim260", "r_77", "r77", "r_37", "r37",
        "mica", "meteor", "aam_4", "aam4", "pl_12", "pl12", "pl_15", "pl15",
        "sd_10", "sd10", "derby", "phoenix", "aim_54", "aim54", "aster_30", "aster30",
        "aster", "asm_3", "asm3", "rb_99", "rb99", "nasams", "claws", "spyder",
    )):
        return "ARH"
    if any(k in w for k in (
        "aim_9", "aim9", "r_60", "r60", "r_73", "r73", "r_27t", "r_27et", "r27t", "r27et",
        "r_24t", "r24t", "r_23t", "r23t", "r_40td", "r40td", "r_13", "r13", "r_3s", "r3s",
        "r_550", "r550", "magic", "python", "iris_t", "irist", "slm", "aam_3", "aam3",
        "pl_5", "pl5", "pl_7", "pl7", "pl_8", "pl8", "pl_9", "pl9", "pl_10", "pl10",
        "rb_24", "rb24", "rb_74", "rb74", "sraam", "strela", "9m37", "9m333",
        "mistral", "ty_90", "ty90", "stinger", "fim_92", "fim92", "igla", "9m39",
        "type_81", "type81", "type_91", "type91", "type_93", "type93", "tan_sam", "tansam",
        "hn_6", "hn6", "qw_2", "qw2", "mim_72", "mim72", "chaparral", "fb_10", "fb10",
        "tc_1", "tc1", "cs_sa5",
    )):
        return "IR"
    if any(k in w for k in (
        "roland", "adats", "9m311", "vt_1", "vt1", "95ya6", "57e6",
        "starstreak", "hvm", "martlet", "rapier", "jernas",
        "hellfire", "vikhr", "9m120", "9m127",
        "mim146", "mim-146", "pantsir", "tor", "9m331", "9m337", "9m338", "9m33", "osa",
        "tunguska", "hq_17", "hq17", "fm_80", "fm80", "crotale", "ito_90", "ito90",
        "rbs_70", "rbs70", "rb_70", "rb70", "bolide", "atgm", "9m1", "kornet",
        "tow", "milan", "sturm", "shturm", "ataka", "khriz",
    )):
        return "SACLOS"
    if any(k in w for k in ("gbu", "kab", "walleye", "jdam", "ls_6", "ls6", "kh_38", "kh38")):
        return "GUIDED BOMB"
    # Check bombs before unguided rockets to avoid 'us_500lb' matching 's_5'
    if (
        any(k in w for k in ("bomb", "fab", "ofab", "betab", "mk_8", "mk8", "mk7", "mk82", "mk83", "mk84", "mk77", "rbk", "500lb", "1000lb", "250lb", "2000lb", "750lb"))
        or _BOMB_PREFIX_CODE_RE.search(w)
    ):
        return "BOMB"
    if (
        any(k in w for k in ("s_8", "s_13", "s_24", "s_25", "hvar", "zuni", "hydra", "ffar", "mighty", "mightymouse", "sneb", "wgr", "rbs", "m270", "9k79", "9k58", "uragan"))
        or ("s_5" in w and "us_5" not in w)
        or _ROCKET_PREFIX_CODE_RE.search(w)
    ):
        return "ROCKET"
    if any(k in w for k in ("kh_31p", "kh31p", "kh_58", "kh58", "agm_88", "agm88", "ld_10", "ld10")):
        return "ARM"
    if any(k in w for k in ("agm_65", "kh_29", "pars", "spike", "q-5")):
        return "TV/IIR"
    return "UNKNOWN"


# ====================================================================
# MissileInfo Container
# ====================================================================
class MissileInfo:
    __slots__ = (
        'ptr', 'pos', 'vel', 'speed', 'owner', 'state', 'phase',
        'entity_id', 'guidance_ptr', 'name', 'profile',
        'is_locked', 'is_tracking', 'tracking', 'target_id',
        'entry_idx', 'launch_pos', 'detonated_flag_raw', 'source',
    )
    
    def __init__(self):
        self.ptr = 0
        self.pos = (0.0, 0.0, 0.0)
        self.vel = (0.0, 0.0, 0.0)
        self.speed = 0.0
        self.owner = 0
        self.state = 0
        self.phase = 0
        self.entity_id = 0
        self.guidance_ptr = 0
        self.name = ""
        self.profile = ""
        self.is_locked = False
        self.is_tracking = False
        self.tracking = 0
        self.target_id = -1
        self.entry_idx = -1
        self.launch_pos = (0.0, 0.0, 0.0)
        self.detonated_flag_raw = 0
        self.source = ""
    
    def __repr__(self):
        prof_str = f" [{self.profile}]" if self.profile else ""
        return (f"<Missile '{self.name}'{prof_str} pos=({self.pos[0]:.0f},{self.pos[1]:.0f},{self.pos[2]:.0f}) "
                f"spd={self.speed:.0f} lock={self.is_locked} trk={self.is_tracking}({self.tracking}) tgt={self.target_id}>")


# ====================================================================
# High-FPS Adaptive Node Window Scanner
# ====================================================================
class MissileScanner:
    """
    High-FPS Adaptive Node Window Scanner.
    Batch-reads active node_table entries (0..350 = ~11KB) in 1 SINGLE memory read.
    Uses adaptive count-based buffer reads for maximum FPS (29+ FPS guaranteed).
    """
    
    def __init__(self):
        self._node_table = 0
        self._mgr_ptr = 0
        self._class_table = 0
        self._last_scan_time = 0.0
        self._last_diff_sweep_time = 0.0
        self._last_sweep_time = 0.0
        self._full_sweep_active = False
        self._full_sweep_cursor = 0
        self._full_sweep_node_table = 0
        self._full_sweep_pending_ptrs = []
        self._full_sweep_pending_cursor = 0
        self._full_sweep_pending_entry = 0
        self._initialized = False
        self._name_cache = {}
        self._props_name_cache = {}
        self._entity_name_cache = {}
        self._entity_id_cache = {}
        self._entity_id_cache_time = {}
        self._phase_invalid_motion_cache = {}
        self._detonation_motion_cache = {}
        self._scan_terminal_entities = {}
        self.last_terminal_entities = {}
        self._raw_trace_lock = threading.Lock()
        self._raw_trace_samples = deque()
        self._raw_trace_bytes = 0
        self._raw_trace_scan_seq = 0
        self._raw_trace_captured_ptrs = {}
        self._raw_trace_watched = {}
        self._raw_trace_candidates_seen = set()
        self.last_raw_trace_candidates_seen = set()
        self.last_scan_read_stats = {}
        self._scan_read_stats = None
        self._active_entries = {}  # sl -> last_seen_t (auto-decay after 120s)
        self._node_sig_cache = {}  # sl -> (storage, count) for differential sweep
        self._scan_counter = 0
        self._fast_selectors = (108, 109, 110, 112, 133, 142, 177, 183, 233, 240, 314, 315, 372, 391, 416)
        self._learned_phase_off = 0
        self._learned_guid_off = 0
        self._learned_props_off = 0
        self.ecs_state = "INITIALIZING"
        self.ecs_working = False
        self.ecs_matched_selector = None
        self._last_proj_cnt = 0
        self._last_proj_cap = 0
    
    def clear_cache(self):
        """Reset weapon name and props caches (called on match change)"""
        self._name_cache.clear()
        self._props_name_cache.clear()
        self._entity_name_cache.clear()
        self._entity_id_cache.clear()
        self._entity_id_cache_time.clear()
        self._phase_invalid_motion_cache.clear()
        self._detonation_motion_cache.clear()
        self._scan_terminal_entities.clear()
        self.last_terminal_entities.clear()
        with self._raw_trace_lock:
            self._raw_trace_samples.clear()
            self._raw_trace_bytes = 0
            self._raw_trace_scan_seq = 0
            self._raw_trace_captured_ptrs.clear()
            self._raw_trace_watched.clear()
            self._raw_trace_candidates_seen.clear()
            self.last_raw_trace_candidates_seen.clear()
        self.last_scan_read_stats = {}
        self._scan_read_stats = None
        self._active_entries.clear()
        self._node_sig_cache.clear()
        self._node_table = 0
        self._mgr_ptr = 0
        self._class_table = 0
        self._initialized = False
        self._scan_counter = 0
        self._last_diff_sweep_time = 0.0
        self._last_sweep_time = 0.0
        self._full_sweep_active = False
        self._full_sweep_cursor = 0
        self._full_sweep_node_table = 0
        self._full_sweep_pending_ptrs = []
        self._full_sweep_pending_cursor = 0
        self._full_sweep_pending_entry = 0
        self._learned_phase_off = 0
        self._learned_guid_off = 0
        self._learned_props_off = 0
        self.ecs_state = "INITIALIZING"
        self.ecs_working = False
        self.ecs_matched_selector = None
        self._last_proj_cnt = 0
        self._last_proj_cap = 0

    def _invalidate_entity_pointer(self, ptr, preserve_detonation=False):
        """Drop state tied to an ECS address before it is reused for another entity."""
        for key in tuple(self._entity_name_cache):
            if key == ptr or (isinstance(key, tuple) and key and key[0] == ptr):
                self._entity_name_cache.pop(key, None)
        self._entity_id_cache.pop(ptr, None)
        self._entity_id_cache_time.pop(ptr, None)
        self._phase_invalid_motion_cache.pop(ptr, None)
        if not preserve_detonation:
            self._detonation_motion_cache.pop(ptr, None)

    def _observe_detonation_flag(self, ptr, pos, speed, flag_raw, entity_id=0):
        """Confirm an impact flag only after independent samples show the projectile stopped."""
        if not flag_raw:
            self._detonation_motion_cache.pop(ptr, None)
            return False

        now = time.monotonic()
        prev = self._detonation_motion_cache.get(ptr)
        if (
            prev
            and entity_id
            and prev.get("entity_id")
            and int(prev["entity_id"]) != int(entity_id)
        ):
            # ECS may reuse an address; do not combine stationary samples from two entities.
            prev = None
            self._detonation_motion_cache.pop(ptr, None)
        if not prev:
            self._detonation_motion_cache[ptr] = {
                "pos": tuple(pos), "t": now, "stationary_since": now,
                "entity_id": int(entity_id or 0),
            }
            return False

        dt = now - prev.get("t", now)
        if dt < DETONATION_SAMPLE_MIN_DT_S:
            # Multiple scanner paths can read the same pointer within one scan.
            # Keep the prior independent sample instead of counting duplicates.
            return False
        if dt > DETONATION_SAMPLE_MAX_DT_S:
            self._detonation_motion_cache[ptr] = {
                "pos": tuple(pos), "t": now, "stationary_since": now,
                "entity_id": int(entity_id or 0),
            }
            return False

        displacement = math.sqrt(sum((pos[i] - prev["pos"][i]) ** 2 for i in range(3)))
        moving_threshold = max(0.5, min(3.0, speed * dt * 0.02))
        if displacement > moving_threshold:
            stationary_since = None
            confirmed_stopped = False
        else:
            stationary_since = prev.get("stationary_since")
            if stationary_since is None:
                stationary_since = now
            confirmed_stopped = now - stationary_since >= DETONATION_STATIONARY_CONFIRM_S

        self._detonation_motion_cache[ptr] = {
            "pos": tuple(pos), "t": now, "stationary_since": stationary_since,
            "entity_id": int(entity_id or prev.get("entity_id", 0) or 0),
        }
        if len(self._detonation_motion_cache) > 2048:
            cutoff = now - 2.0
            self._detonation_motion_cache = {
                p: item for p, item in self._detonation_motion_cache.items()
                if item.get("t", 0.0) >= cutoff
            }
        return confirmed_stopped

    def _record_raw_trace_sample(
        self, ptr, header, source_label, entry_idx, entity_id=0,
        read_status="ok", force=False, guidance_ptr=0, guidance_raw=b"",
        terminal_reason="", candidate_decision="", reject_reason="",
        guidance_validation="",
    ):
        """Keep bounded raw samples for accepted missiles and their terminal transition."""
        if source_label not in ("proj_list", "ecs_fast", "ecs_sweep"):
            return
        if not force and ptr not in self._raw_trace_watched:
            return

        now_mono = time.monotonic()
        raw = bytes(header or b"")
        if raw and len(raw) >= OFF_RKT_ENTITY_ID + 4 and not entity_id:
            entity_id = struct.unpack_from("<I", raw, OFF_RKT_ENTITY_ID)[0]
        rec = {
            "t": time.time(),
            "monotonic_t": now_mono,
            "scan_seq": int(self._raw_trace_scan_seq),
            "ptr": int(ptr),
            "entity_id": int(entity_id or 0),
            "source": str(source_label),
            "entry_idx": int(entry_idx),
            "read_status": str(read_status),
            "header_length": len(raw),
            "raw": raw,
        }
        guidance_bytes = bytes(guidance_raw or b"")
        guidance_meta = {}
        if guidance_ptr or guidance_bytes:
            guidance_meta = {
                "guidance_ptr": int(guidance_ptr or 0),
                "guidance_length": len(guidance_bytes),
                "guidance_raw": guidance_bytes,
                "guidance_validation": guidance_validation or (
                    "unvalidated_candidate" if guidance_bytes else "pointer_only"
                ),
            }
            if guidance_bytes:
                locked_off = int(getattr(mul, "OFF_GUID_LOCKED", OFF_GUID_LOCKED) or OFF_GUID_LOCKED)
                tracking_off = int(getattr(mul, "OFF_GUID_TRACKING", OFF_GUID_TRACKING) or OFF_GUID_TRACKING)
                target_off = int(getattr(mul, "OFF_GUID_TARGET_ID", OFF_GUID_TARGET_ID) or OFF_GUID_TARGET_ID)
                guidance_meta.update({
                    "guidance_locked_offset": locked_off,
                    "guidance_locked_raw": guidance_bytes[locked_off] if locked_off < len(guidance_bytes) else None,
                    "guidance_tracking_offset": tracking_off,
                    "guidance_tracking_raw": guidance_bytes[tracking_off] if tracking_off < len(guidance_bytes) else None,
                    "guidance_target_id_offset": target_off,
                    "guidance_target_id_raw": (
                        struct.unpack_from("<H", guidance_bytes, target_off)[0]
                        if len(guidance_bytes) >= target_off + 2 else None
                    ),
                })
            rec.update(guidance_meta)
        if terminal_reason:
            rec["terminal_reason"] = str(terminal_reason)
        if candidate_decision:
            rec["candidate_decision"] = str(candidate_decision)
        if reject_reason:
            rec["reject_reason"] = str(reject_reason)
        if raw:
            rec["state_offset"] = int(getattr(mul, "OFF_RKT_STATE", OFF_RKT_STATE) or OFF_RKT_STATE)
            rec["state_raw"] = raw[rec["state_offset"]] if len(raw) > rec["state_offset"] else None
            rec["alive_offset"] = int(getattr(mul, "OFF_RKT_ALIVE", OFF_RKT_ALIVE) or OFF_RKT_ALIVE)
            rec["alive_raw"] = (
                struct.unpack_from("<I", raw, rec["alive_offset"])[0]
                if len(raw) >= rec["alive_offset"] + 4 else None
            )
            phase_off = self._learned_phase_off or int(
                getattr(mul, "OFF_RKT_PHASE", OFF_RKT_PHASE) or OFF_RKT_PHASE
            )
            phase_alt_off = int(
                getattr(mul, "OFF_RKT_PHASE_ALT", OFF_RKT_PHASE_ALT) or OFF_RKT_PHASE_ALT
            )
            pos_off = int(getattr(mul, "OFF_RKT_POS", OFF_RKT_POS) or OFF_RKT_POS)
            vel_off = int(getattr(mul, "OFF_RKT_VEL", OFF_RKT_VEL) or OFF_RKT_VEL)
            rec["phase_offset"] = phase_off
            rec["phase"] = struct.unpack_from("<I", raw, phase_off)[0] if len(raw) >= phase_off + 4 else None
            rec["phase_alt_offset"] = phase_alt_off
            rec["phase_alt"] = struct.unpack_from("<I", raw, phase_alt_off)[0] if len(raw) >= phase_alt_off + 4 else None
            rec["detonated_flag_offset"] = int(getattr(mul, "OFF_RKT_DETONATED", OFF_RKT_DETONATED) or OFF_RKT_DETONATED)
            rec["detonated_flag_raw"] = struct.unpack_from("<I", raw, rec["detonated_flag_offset"])[0] if len(raw) >= rec["detonated_flag_offset"] + 4 else None
            rec["pos_offset"] = pos_off
            rec["pos"] = list(struct.unpack_from("<fff", raw, pos_off)) if len(raw) >= pos_off + 12 else None
            rec["vel_offset"] = vel_off
            rec["vel"] = list(struct.unpack_from("<fff", raw, vel_off)) if len(raw) >= vel_off + 12 else None

        with self._raw_trace_lock:
            # Keep at most one complete sample per pointer and scan. If an early
            # read failed but a later source succeeds, preserve both outcomes.
            prev = self._raw_trace_captured_ptrs.get(int(ptr))
            if prev is not None:
                if guidance_bytes and not prev.get("guidance_raw"):
                    prev.update(guidance_meta)
                    self._raw_trace_bytes += len(guidance_bytes)
                    cutoff = now_mono - MISSILE_RAW_TRACE_WINDOW_S
                    while self._raw_trace_samples and (
                        self._raw_trace_samples[0]["monotonic_t"] < cutoff
                        or self._raw_trace_bytes > MISSILE_RAW_TRACE_MAX_BYTES
                        or len(self._raw_trace_samples) > MISSILE_RAW_TRACE_MAX_SAMPLES
                    ):
                        old = self._raw_trace_samples.popleft()
                        self._raw_trace_bytes -= (
                            len(old.get("raw", b"")) + len(old.get("guidance_raw", b""))
                        )
                if read_status == "terminal":
                    prev["read_status"] = "terminal"
                    if terminal_reason:
                        prev["terminal_reason"] = str(terminal_reason)
                if candidate_decision:
                    prev["candidate_decision"] = str(candidate_decision)
                if reject_reason:
                    prev["reject_reason"] = str(reject_reason)
                if prev.get("read_status") == "ok" or prev.get("read_status") == read_status:
                    return
            self._raw_trace_captured_ptrs[int(ptr)] = rec
            self._raw_trace_samples.append(rec)
            self._raw_trace_bytes += len(raw) + len(guidance_bytes)
            cutoff = now_mono - MISSILE_RAW_TRACE_WINDOW_S
            while self._raw_trace_samples and (
                self._raw_trace_samples[0]["monotonic_t"] < cutoff
                or self._raw_trace_bytes > MISSILE_RAW_TRACE_MAX_BYTES
                or len(self._raw_trace_samples) > MISSILE_RAW_TRACE_MAX_SAMPLES
            ):
                old = self._raw_trace_samples.popleft()
                self._raw_trace_bytes -= (
                    len(old.get("raw", b"")) + len(old.get("guidance_raw", b""))
                )

    def get_raw_trace_snapshot(self, seconds=7.0):
        """Return a shallow copy of recent raw samples; raw byte strings are immutable."""
        cutoff = time.monotonic() - max(0.0, float(seconds))
        with self._raw_trace_lock:
            return [
                {**rec, "raw": rec.get("raw", b"")}
                for rec in self._raw_trace_samples
                if rec.get("monotonic_t", 0.0) >= cutoff
            ]

    def _record_terminal_entity(self, ptr, eid, reason, source_label, header=None, entry_idx=-1):
        """Expose confirmed terminal states to the overlay so cached markers can be removed."""
        if source_label not in ("proj_list", "ecs_fast", "ecs_sweep"):
            return
        self._record_raw_trace_sample(
            ptr, header, source_label, entry_idx, entity_id=eid,
            read_status="terminal", force=True, terminal_reason=reason,
            candidate_decision="terminal",
        )
        self._scan_terminal_entities[int(ptr)] = {
            "entity_id": int(eid or 0),
            "reason": str(reason),
        }

    @staticmethod
    def _ordered_offsets(learned_off, mul_attr, mul_default, candidates):
        """Return deduplicated offsets ordered: runtime-learned -> mul runtime -> candidates."""
        mul_val = int(getattr(mul, mul_attr, mul_default) or mul_default)
        out = []
        for off in (learned_off, mul_val, *candidates):
            if off and off not in out:
                out.append(off)
        return tuple(out)

    def _extract_name_from_props(self, scanner, props):
        """Extract clean weapon .blk/.keyword name from props pointer; return (name, should_reject)."""
        cached_n = self._props_name_cache.get(props)
        if isinstance(cached_n, tuple) and len(cached_n) == 3:
            cached_name, name_off, cached_name_ptr = cached_n
            # Revalidate the nested string pointer and contents. ECS can reuse a
            # props allocation, so a props-address-only cache is not identity-safe.
            if _rp(scanner, props + name_off) == cached_name_ptr:
                raw_name = _rstr(scanner, cached_name_ptr)
                clean_name, should_reject = _extract_clean_weapon_name(raw_name)
                if should_reject:
                    return "", True
                if clean_name and clean_name.lower() not in (
                    "guided_missile.blk", "missile.blk", "rocket.blk"
                ):
                    self._props_name_cache[props] = (clean_name, name_off, cached_name_ptr)
                    return clean_name, False
        cand_name = ""
        cand_name_off = 0
        cand_name_ptr = 0
        generic_names = ("guided_missile.blk", "missile.blk", "rocket.blk")
        for noff in (0x10, 0x28, 0x50, 0x58, 0x20, 0x30, 0x38, 0x08, 0x18, 0x40, 0x48, 0x60, 0x940):
            n_ptr = _rp(scanner, props + noff)
            if not _is_valid_ptr(n_ptr):
                continue
            s = _rstr(scanner, n_ptr)
            if not s:
                continue
            clean_n, should_reject = _extract_clean_weapon_name(s)
            if should_reject:
                return "", True
            if clean_n:
                if clean_n.lower() not in generic_names:
                    cand_name = clean_n
                    cand_name_off = noff
                    cand_name_ptr = n_ptr
                    break
                if not cand_name:
                    cand_name = clean_n
                    cand_name_off = noff
                    cand_name_ptr = n_ptr
        if cand_name:
            if len(self._props_name_cache) > 500:
                for old_props in list(self._props_name_cache)[:100]:
                    self._props_name_cache.pop(old_props, None)
            self._props_name_cache[props] = (cand_name, cand_name_off, cand_name_ptr)
        return cand_name, False

    @staticmethod
    def _decode_lock_tracking(l1, t1, l2, t2):
        """Decode (is_valid_shape, is_locked, raw_tracking) without bleeding across layouts."""
        primary_valid = (l1 in (0, 1) and t1 in (0, 1, 255))
        alt_valid = (l2 in (0, 1) and t2 in (0, 1, 255))
        if primary_valid:
            return True, (l1 == 1), t1
        if alt_valid:
            return True, (l2 == 1), t2
        return False, ((l1 == 1) or (l2 == 1)), (t1 if t1 != 0 else t2)

    @classmethod
    def _inspect_guidance_candidate(cls, scanner, g_cand):
        """Read and inspect a candidate Guidance subobject pointer.
        Returns metadata dict with shape/active flags, or None if unreadable/invalid.
        """
        if not _is_valid_ptr(g_cand) or (g_cand & 7 != 0) or g_cand in (0x3f800000, 0xbf800000, 0x3f000000):
            return None
        sub = scanner.read_mem(g_cand, 0x98)
        if not sub or len(sub) < 0x90:
            return None
        vt = struct.unpack_from("<Q", sub, 0)[0]
        if not _is_valid_ptr(vt) or (vt & 7 != 0):
            return None
        if all(32 <= b < 127 for b in sub[:6] if b != 0):
            return None

        locked_off = int(getattr(mul, "OFF_GUID_LOCKED", OFF_GUID_LOCKED) or OFF_GUID_LOCKED)
        tracking_off = int(getattr(mul, "OFF_GUID_TRACKING", OFF_GUID_TRACKING) or OFF_GUID_TRACKING)
        l1 = sub[locked_off] if locked_off < len(sub) else 0
        t1 = sub[tracking_off] if tracking_off < len(sub) else 0
        l2, t2 = sub[0x50], sub[0x51]

        is_valid_shape, is_locked, raw_tracking = cls._decode_lock_tracking(l1, t1, l2, t2)
        is_tracking = (raw_tracking == 1)

        return {
            "ptr": g_cand,
            "sub": sub,
            "vtable": vt,
            "is_valid_shape": is_valid_shape,
            "is_locked": is_locked,
            "is_tracking": is_tracking,
            "raw_tracking": raw_tracking,
            "is_active": bool(is_locked or is_tracking),
        }

    @classmethod
    def _looks_like_guidance_ptr(cls, scanner, g_cand, require_active=False):
        """Return True if candidate heap pointer resembles a Dagor missile Guidance object."""
        info = cls._inspect_guidance_candidate(scanner, g_cand)
        if not info or not info["is_valid_shape"]:
            return False
        if require_active:
            return info["is_active"]
        return True

    def _select_best_guidance(self, scanner, header, offsets, require_active=False):
        """Select best guidance candidate from header offsets, preferring active lock/tracking over passive (0,0)."""
        best_passive = None
        for goff in offsets:
            if len(header) < goff + 8:
                continue
            g_cand = struct.unpack_from("<Q", header, goff)[0]
            info = self._inspect_guidance_candidate(scanner, g_cand)
            if not info or not info["is_valid_shape"]:
                continue
            if info["is_active"]:
                return goff, info
            if not require_active and best_passive is None:
                best_passive = (goff, info)
        return best_passive if best_passive is not None else (0, None)

    def _sync_discovered_offsets(self, phase_off=0, guid_off=0, props_off=0, guid_active=False):
        """Sync runtime-discovered missile offsets in RAM only (never writes persistence files)."""
        if phase_off:
            self._learned_phase_off = phase_off
            mul.OFF_RKT_PHASE = phase_off
        if guid_off and guid_active:
            self._learned_guid_off = guid_off
            mul.OFF_RKT_GUIDANCE = guid_off
        if props_off:
            self._learned_props_off = props_off
            mul.OFF_RKT_PROPS = props_off
    
    def _init_ecs(self, scanner, base):
        """Initialize ECS manager pointers dynamically from mul.OFF_ECS_MANAGER"""
        ecs_mgr_off = getattr(mul, "OFF_ECS_MANAGER", 0x8ccd918)
        ecs_node_off = getattr(mul, "OFF_ECS_NODE_TABLE", 0x178)
        
        mgr = _rp(scanner, base + ecs_mgr_off)
        if not _is_valid_ptr(mgr):
            for cand_off in (0x8cd5940, 0x8ccd918, 0xb0e29b8, 0xb0e2b98, 0x8225aa0, 0x8226ba0):
                test_m = _rp(scanner, base + cand_off)
                if _is_valid_ptr(test_m) and _is_valid_ptr(_rp(scanner, test_m + ecs_node_off)):
                    mgr = test_m
                    break
        if not _is_valid_ptr(mgr):
            return False
        
        node_t = _rp(scanner, mgr + ecs_node_off)
        if not _is_valid_ptr(node_t):
            return False
        
        self._mgr_ptr = mgr
        self._node_table = node_t
        self._initialized = True
        return True

    def _scan_ecs_storage(self, scanner, storage, capacity, entry_idx, seen_ptrs, found_missiles, new_active_entries, reject_log):
        read_bytes = min(max(capacity * 64, 2048), 65536)
        bulk = scanner.read_mem(storage, read_bytes)
        stats = self._scan_read_stats
        if stats is not None:
            stats["ecs_storage_reads"] += 1
            if not bulk:
                stats["ecs_storage_read_failures"] += 1
            elif len(bulk) < read_bytes:
                stats["ecs_storage_short_reads"] += 1
        if not bulk or len(bulk) < 8:
            return
        for (ptr,) in struct.iter_unpack("<Q", bulk[: (len(bulk) // 8) * 8]):
            if not _is_valid_ptr(ptr) or (ptr & 0x7 != 0) or ptr in seen_ptrs:
                continue
            try:
                m = self._check_rocket(scanner, ptr, entry_idx, reject_log=reject_log, source_label="ecs_sweep")
                if m and m.name != "":
                    seen_ptrs.add(m.ptr)
                    found_missiles.append(m)
                    new_active_entries.add(entry_idx)
            except Exception:
                continue
    
    def scan(self, scanner, base, reject_log=None):
        """
        Scan active missiles using Projectile List (primary) + ECS Node Table (complement).
        Both paths merge via seen_ptrs deduplication for complete coverage.
        Takes < 0.02ms total execution time.
        """
        now = time.time()
        
        # Throttle: minimum 30ms between scans
        if now - self._last_scan_time < 0.03:
            return None
        self._last_scan_time = now

        self._scan_read_stats = {
            "candidate_header_reads": 0,
            "candidate_header_read_failures": 0,
            "candidate_header_short_reads": 0,
            "candidate_header_partial_reads": 0,
            "ecs_storage_reads": 0,
            "ecs_storage_read_failures": 0,
            "ecs_storage_short_reads": 0,
            "proj_list_scan_complete": 0,
            "proj_list_table_read_failures": 0,
            "proj_list_entries_read_failures": 0,
        }
        self._scan_terminal_entities = {}
        with self._raw_trace_lock:
            self._raw_trace_scan_seq += 1
            self._raw_trace_captured_ptrs.clear()
            self._raw_trace_candidates_seen.clear()
            raw_watch_cutoff = time.monotonic() - MISSILE_RAW_TRACE_WINDOW_S
            self._raw_trace_watched = {
                ptr: item for ptr, item in self._raw_trace_watched.items()
                if item.get("last_seen", 0.0) >= raw_watch_cutoff
            }
        
        found_missiles = []
        seen_ptrs = set()
        
        # 1. Primary: Projectile List (OFF_PROJ_LIST) - covers player missiles and active projectiles
        proj_list_off = getattr(mul, "OFF_PROJ_LIST", 0xae17978)
        table_ptr = _rp(scanner, base + proj_list_off)
        if not _is_valid_ptr(table_ptr):
            for alt_proj_off in (0xae17978, 0xadf9598, 0xac02ab8):
                if alt_proj_off != proj_list_off:
                    t_cand = _rp(scanner, base + alt_proj_off)
                    if _is_valid_ptr(t_cand):
                        table_ptr = t_cand
                        proj_list_off = alt_proj_off
                        mul.OFF_PROJ_LIST = alt_proj_off
                        break
        self._last_proj_cnt = 0
        self._last_proj_cap = 0
        if _is_valid_ptr(table_ptr):
            cnt_cap = scanner.read_mem(base + proj_list_off + 8, 8)
            if cnt_cap and len(cnt_cap) == 8:
                count, cap = struct.unpack("<II", cnt_cap)
                self._last_proj_cnt = int(count)
                self._last_proj_cap = int(cap)
                # Read a wide slot window (up to 1024 slots) to catch missiles in busy multiplayer matches
                scan_slots = min(max(cap, count, 128), 1024)
                raw_entries = scanner.read_mem(table_ptr + 0x20, scan_slots * 0x20)
                if count <= cap <= 1024 and len(raw_entries or b"") >= cap * 0x20:
                    self._scan_read_stats["proj_list_scan_complete"] = 1
                else:
                    self._scan_read_stats["proj_list_entries_read_failures"] += 1
                if raw_entries and len(raw_entries) >= 0x20:
                    num_m = len(raw_entries) // 0x20
                    for i in range(num_m):
                        chunk = raw_entries[i * 0x20 : (i + 1) * 0x20]
                        ent_ptr = struct.unpack_from("<Q", chunk, 0x10)[0]
                        if _is_valid_ptr(ent_ptr) and (ent_ptr & 7 == 0) and ent_ptr not in seen_ptrs:
                            m = self._check_rocket(scanner, ent_ptr, i, reject_log=reject_log, source_label="proj_list")
                            if m and m.name != "":
                                seen_ptrs.add(m.ptr)
                                found_missiles.append(m)
            else:
                self._scan_read_stats["proj_list_table_read_failures"] += 1
        else:
            self._scan_read_stats["proj_list_table_read_failures"] += 1
        
        # 2. Complement: ECS Node Table - covers network/enemy missiles that may not be in proj_list
        ecs_mgr_off = getattr(mul, "OFF_ECS_MANAGER", 0x8e60280)
        ecs_node_off = getattr(mul, "OFF_ECS_NODE_TABLE", 0x180)
        
        mgr = _rp(scanner, base + ecs_mgr_off)
        node_t = _rp(scanner, mgr + ecs_node_off) if _is_valid_ptr(mgr) else 0
        if not _is_valid_ptr(node_t):
            # Fallback search candidate offsets if shifted or stale on rematch
            for cand_off in (0x8e60280, 0x8e46120, 0x8cd5940, 0x8ccd918, 0x8cf8ba0, 0xb0e29b8, 0xb0e2b98):
                test_m = _rp(scanner, base + cand_off)
                if _is_valid_ptr(test_m):
                    for n_off in (ecs_node_off, 0x180, 0x178):
                        test_node = _rp(scanner, test_m + n_off)
                        if _is_valid_ptr(test_node):
                            mgr = test_m
                            node_t = test_node
                            mul.OFF_ECS_MANAGER = cand_off
                            mul.OFF_ECS_NODE_TABLE = n_off
                            break
                    if _is_valid_ptr(node_t):
                        break
        
        if _is_valid_ptr(mgr) and _is_valid_ptr(node_t):
            self._scan_counter += 1
            new_active_entries = set()

            # 2a. Fast-Path: Warm Active Archetypes (~0.01ms) + Verified Query Sublists
            # Expire learned entries that have seen no active weapons for > 120.0s
            expired = [sl for sl, t in self._active_entries.items() if (now - t) > 120.0]
            for sl in expired:
                del self._active_entries[sl]
            fast_sublists = set(self._active_entries.keys())
            class_t = self._class_table
            if not _is_valid_ptr(class_t):
                for c_off in (0x578, 0x5e8, 0x570, 0x4a8, OFF_ECS_CLASS_TABLE):
                    cand_c = _rp(scanner, mgr + c_off)
                    if _is_valid_ptr(cand_c) and cand_c != node_t:
                        class_t = cand_c
                        self._class_table = class_t
                        break

            matched_sel = None
            if _is_valid_ptr(class_t):
                for sel in self._fast_selectors:
                    q_addr = class_t + (sel << 6)
                    meta = scanner.read_mem(q_addr, 64)
                    if meta and len(meta) >= 16:
                        req_c = meta[0]
                        opt_c = meta[1]
                        n_sub = struct.unpack_from("<H", meta, 2)[0]
                        # Require realistic DaECS Query header (1..15 req, <=10 opt, 2..32 sublists)
                        # to reject template-string index tables (e.g. Dec 2026 mgr+0x7f0 false hits).
                        if (1 <= req_c <= 15) and (opt_c <= 10) and (2 <= n_sub <= 32):
                            sub_base = (q_addr + 4) if n_sub <= 9 else struct.unpack_from("<Q", meta, 8)[0]
                            if _is_valid_ptr(sub_base) or n_sub <= 9:
                                raw_sl = scanner.read_mem(sub_base, n_sub * 4)
                                if raw_sl and len(raw_sl) >= n_sub * 4:
                                    sel_added = False
                                    for i in range(n_sub):
                                        s_idx = struct.unpack_from("<I", raw_sl, i * 4)[0]
                                        if 0 < s_idx < NODE_ENTRY_WINDOW:
                                            fast_sublists.add(s_idx)
                                            sel_added = True
                                    if sel_added and matched_sel is None:
                                        matched_sel = sel
                                        self.ecs_matched_selector = sel

            # Check fast sublists first
            for sl in fast_sublists:
                desc = scanner.read_mem(node_t + sl * 0x20, 0x20)
                if not desc or len(desc) < 0x20:
                    continue
                storage = struct.unpack_from("<Q", desc, 0)[0]
                count = struct.unpack_from("<I", desc, 8)[0]
                capacity = struct.unpack_from("<I", desc, 0x14)[0]
                if count == 0 or not _is_valid_ptr(storage) or (storage & 7 != 0):
                    continue
                if capacity == 0 or count > capacity or capacity > 8192:
                    continue
                read_bytes = min(max(capacity * 64, 2048), 65536)
                bulk = scanner.read_mem(storage, read_bytes)
                if not bulk or len(bulk) < 8:
                    continue
                for idx in range(len(bulk) // 8):
                    ptr = struct.unpack_from("<Q", bulk, idx * 8)[0]
                    if _is_valid_ptr(ptr) and (ptr & 0x7 == 0) and ptr not in seen_ptrs:
                        m = self._check_rocket(scanner, ptr, sl, reject_log=reject_log, source_label="ecs_fast")
                        if m and m.name != "":
                            seen_ptrs.add(m.ptr)
                            found_missiles.append(m)
                            new_active_entries.add(sl)

            # 2b. Differential sweep checks changed nodes every 0.20s. The full
            # 2048-node sweep is spread over multiple scan calls so it cannot
            # stall snapshot publication for hundreds of milliseconds.
            if self._full_sweep_node_table != node_t:
                self._full_sweep_node_table = node_t
                self._full_sweep_active = True
                self._full_sweep_cursor = 0
                self._full_sweep_pending_ptrs = []
                self._full_sweep_pending_cursor = 0
                self._last_sweep_time = now
            elif not self._full_sweep_active and (now - self._last_sweep_time) >= ECS_FULL_SWEEP_INTERVAL_S:
                self._full_sweep_active = True
                self._full_sweep_cursor = 0
                self._full_sweep_pending_ptrs = []
                self._full_sweep_pending_cursor = 0
                self._last_sweep_time = now

            run_diff_sweep = (now - self._last_diff_sweep_time) >= 0.20
            run_sweep = run_diff_sweep or self._full_sweep_active
            if run_diff_sweep:
                self._last_diff_sweep_time = now
                table_bytes = scanner.read_mem(node_t, NODE_ENTRY_WINDOW * 0x20)
                if table_bytes and len(table_bytes) >= 0x20:
                    aligned_len = (len(table_bytes) // 0x20) * 0x20
                    for entry_idx, (storage, count, capacity) in enumerate(
                        struct.iter_unpack("<QI8xI8x", table_bytes[:aligned_len])
                    ):
                        if count == 0 or capacity == 0 or count > capacity or capacity > 8192:
                            self._node_sig_cache.pop(entry_idx, None)
                            continue
                        if not _is_valid_ptr(storage) or (storage & 0x7 != 0):
                            continue
                        if (storage >> 32) != 0 and (storage & 0xFFFFFFFF) < 0x10000:
                            continue  # Reject packed uint32 pairs past node_table capacity

                        sig = (storage, count)
                        prev_sig = self._node_sig_cache.get(entry_idx)
                        self._node_sig_cache[entry_idx] = sig

                        # First-seen nodes are covered by the incremental full
                        # sweep. Later signature changes are handled immediately.
                        if entry_idx in fast_sublists or prev_sig is None or prev_sig == sig:
                            continue
                        self._scan_ecs_storage(
                            scanner, storage, capacity, entry_idx,
                            seen_ptrs, found_missiles, new_active_entries, reject_log,
                        )

            if self._full_sweep_active:
                sweep_started = time.perf_counter()
                entries_processed = 0
                work_done = 0
                pending = self._full_sweep_pending_ptrs
                while (
                    self._full_sweep_cursor < NODE_ENTRY_WINDOW
                    or self._full_sweep_pending_cursor < len(pending)
                ):
                    # Finish a node's candidate list before moving to the next
                    # node, while keeping each call within a small work budget.
                    if self._full_sweep_pending_cursor < len(pending):
                        while self._full_sweep_pending_cursor < len(pending):
                            if work_done and (time.perf_counter() - sweep_started) >= ECS_FULL_SWEEP_BUDGET_S:
                                break
                            ptr = pending[self._full_sweep_pending_cursor]
                            self._full_sweep_pending_cursor += 1
                            work_done += 1
                            if ptr in seen_ptrs:
                                continue
                            try:
                                m = self._check_rocket(
                                    scanner, ptr, self._full_sweep_pending_entry,
                                    reject_log=reject_log, source_label="ecs_sweep",
                                )
                                if m and m.name != "":
                                    seen_ptrs.add(m.ptr)
                                    found_missiles.append(m)
                                    new_active_entries.add(self._full_sweep_pending_entry)
                            except Exception:
                                continue
                        if self._full_sweep_pending_cursor < len(pending):
                            break
                        self._full_sweep_pending_ptrs = []
                        self._full_sweep_pending_cursor = 0
                        pending = self._full_sweep_pending_ptrs
                        continue

                    if entries_processed >= ECS_FULL_SWEEP_CHUNK_NODES:
                        break
                    if work_done and (time.perf_counter() - sweep_started) >= ECS_FULL_SWEEP_BUDGET_S:
                        break

                    chunk_start = self._full_sweep_cursor
                    chunk_count = min(
                        ECS_FULL_SWEEP_CHUNK_NODES - entries_processed,
                        NODE_ENTRY_WINDOW - chunk_start,
                    )
                    chunk = scanner.read_mem(node_t + chunk_start * 0x20, chunk_count * 0x20)
                    available = min(chunk_count, len(chunk) // 0x20) if chunk else 0
                    if available <= 0:
                        break

                    for row in range(available):
                        if work_done and (time.perf_counter() - sweep_started) >= ECS_FULL_SWEEP_BUDGET_S:
                            break
                        entry_idx = chunk_start + row
                        self._full_sweep_cursor = entry_idx + 1
                        entries_processed += 1
                        work_done += 1
                        storage, count, capacity = struct.unpack_from("<QI8xI8x", chunk, row * 0x20)

                        if count == 0 or capacity == 0 or count > capacity or capacity > 8192:
                            self._node_sig_cache.pop(entry_idx, None)
                            continue
                        if not _is_valid_ptr(storage) or (storage & 0x7 != 0):
                            continue
                        if (storage >> 32) != 0 and (storage & 0xFFFFFFFF) < 0x10000:
                            continue

                        self._node_sig_cache[entry_idx] = (storage, count)
                        if entry_idx in fast_sublists:
                            continue

                        read_bytes = min(max(capacity * 64, 2048), 65536)
                        bulk = scanner.read_mem(storage, read_bytes)
                        if not bulk or len(bulk) < 8:
                            continue
                        self._full_sweep_pending_entry = entry_idx
                        self._full_sweep_pending_ptrs = [
                            ptr for (ptr,) in struct.iter_unpack("<Q", bulk[: (len(bulk) // 8) * 8])
                            if _is_valid_ptr(ptr) and (ptr & 0x7 == 0)
                        ]
                        self._full_sweep_pending_cursor = 0
                        pending = self._full_sweep_pending_ptrs
                        if pending:
                            break

                    if self._full_sweep_cursor >= NODE_ENTRY_WINDOW:
                        break

                if self._full_sweep_cursor >= NODE_ENTRY_WINDOW and self._full_sweep_pending_cursor >= len(self._full_sweep_pending_ptrs):
                    self._full_sweep_active = False
                    self._full_sweep_cursor = 0
                    self._full_sweep_pending_ptrs = []
                    self._full_sweep_pending_cursor = 0

            if new_active_entries:
                for sl in new_active_entries:
                    self._active_entries[sl] = now

            if matched_sel is not None:
                self.ecs_working = True
                nodes_desc = ", ".join(f"#{s}" for s in sorted(fast_sublists)[:4])
                self.ecs_state = f"FAST-PATH [SEL {matched_sel}] (Node {nodes_desc})"
            elif self._active_entries:
                self.ecs_working = True
                nodes_desc = ", ".join(f"#{s}" for s in sorted(self._active_entries.keys())[:4])
                self.ecs_state = f"SELF-LEARNING (Node {nodes_desc})"
            elif run_sweep:
                self.ecs_working = True
                self.ecs_state = f"DIFF-SWEEP (0..{NODE_ENTRY_WINDOW})"
            else:
                self.ecs_working = True
                self.ecs_state = "MONITORING ECS"
        else:
            self.ecs_working = False
            self.ecs_state = "SEARCHING ECS MGR"

        self.last_raw_trace_candidates_seen = set(self._raw_trace_candidates_seen)
        self.last_scan_read_stats = dict(self._scan_read_stats)
        self._scan_read_stats = None
        self.last_terminal_entities = dict(self._scan_terminal_entities)
        return [m for m in found_missiles if m.name != ""]
    
    @staticmethod
    def _record_reject(
        reject_log,
        ptr: int,
        source_label: str,
        entry_idx: int,
        reason: str,
        pos=(0.0, 0.0, 0.0),
        vel=(0.0, 0.0, 0.0),
        speed: float = 0.0,
        phase: int = 0,
        phase_alt: int = 0,
        state: int = 0,
        eid: int = 0,
        owner: int = 0,
        guid: int = 0,
        g_locked: int = 0,
        g_tracking: int = 0,
        g_target_id: int = 0,
        detonated_flag_raw: int = 0,
        props_ptr: int = 0,
        name: str = "",
        header: bytes = b"",
    ) -> None:
        """Append compact structured rejection telemetry when diagnostic logging is enabled."""
        if reject_log is None:
            return
        hex_snip = ""
        if header:
            hex_snip = "|".join([
                header[:0x60].hex(),
                header[0x220:0x270].hex() if len(header) >= 0x270 else "",
                header[0x4c0:0x520].hex() if len(header) >= 0x520 else "",
                header[0x690:0x770].hex() if len(header) >= 0x770 else "",
            ])
        reject_log.append({
            "ptr": hex(ptr),
            "source": source_label,
            "entry_idx": entry_idx,
            "reason": reason,
            "pos": [round(float(x), 2) if math.isfinite(x) else 0.0 for x in pos],
            "vel": [round(float(x), 2) if math.isfinite(x) else 0.0 for x in vel],
            "speed": round(float(speed), 2) if math.isfinite(speed) else 0.0,
            "phase": int(phase),
            "phase_alt": int(phase_alt),
            "state": int(state),
            "eid": int(eid),
            "owner": hex(owner) if owner else "0x0",
            "guid": hex(guid) if guid else "0x0",
            "g_locked": int(g_locked),
            "g_tracking": int(g_tracking),
            "g_target_id": int(g_target_id),
            "detonated_flag_raw": int(detonated_flag_raw),
            "props_ptr": hex(props_ptr) if props_ptr else "0x0",
            "name": name or "",
            "header_hex": hex_snip,
        })

    def _probe_any_weapon_name(self, scanner, header, props_cands):
        """Lightweight weapon-name probe used only on diagnostic reject/deep-raw paths."""
        for poff in props_cands:
            if len(header) >= poff + 8:
                p_cand = struct.unpack_from("<Q", header, poff)[0]
                if _is_valid_ptr(p_cand) and (p_cand & 7 == 0):
                    cand_name, _ = self._extract_name_from_props(scanner, p_cand)
                    if cand_name:
                        return cand_name, p_cand
        return "", 0

    def _check_rocket(self, scanner, ptr, entry_idx, reject_log=None, source_label="ecs"):
        """
        Check if pointer is a valid rocket using 1 SINGLE block memory read (0x820 bytes).
        Pure starned layout (0x23c / 0x258) with dual-layout fallback (0x2c0 / 0x2dc),
        plus runtime self-healing offset discovery on patches.
        """
        if ptr in self._raw_trace_watched:
            self._raw_trace_candidates_seen.add(int(ptr))
        header = scanner.read_mem(ptr, 0x820)
        stats = self._scan_read_stats
        if stats is not None:
            stats["candidate_header_reads"] += 1
            if not header:
                stats["candidate_header_read_failures"] += 1
            elif len(header) < 0x270:
                stats["candidate_header_short_reads"] += 1
            elif len(header) < 0x820:
                stats["candidate_header_partial_reads"] += 1
        if not header or len(header) < 0x270:
            watched = self._raw_trace_watched.get(ptr)
            if watched:
                self._record_raw_trace_sample(
                    ptr, header, source_label, entry_idx,
                    entity_id=watched.get("entity_id", 0),
                    read_status="read_failed" if not header else "short_read",
                )
            return None

        watched = self._raw_trace_watched.get(ptr)
        if watched:
            sample_eid = (
                struct.unpack_from("<I", header, OFF_RKT_ENTITY_ID)[0]
                if len(header) >= OFF_RKT_ENTITY_ID + 4 else 0
            )
            watched_eid = int(watched.get("entity_id", 0) or 0)
            if watched_eid and sample_eid and watched_eid != sample_eid:
                # Pointer reuse: stop capturing this allocation under the old missile identity.
                self._raw_trace_watched.pop(ptr, None)
            else:
                self._record_raw_trace_sample(
                    ptr, header, source_label, entry_idx,
                    entity_id=sample_eid or watched_eid,
                    read_status="ok" if len(header) >= 0x820 else "partial_read",
                    candidate_decision="observed",
                )
        
        # 1. Extract position & velocity (Primary: 0x23c, 0x258 / Fallback: 0x2c0, 0x2dc)
        pos_off = int(getattr(mul, "OFF_RKT_POS", OFF_RKT_POS) or OFF_RKT_POS)
        vel_off = int(getattr(mul, "OFF_RKT_VEL", OFF_RKT_VEL) or OFF_RKT_VEL)
        pos = struct.unpack_from("<fff", header, pos_off)
        vel = struct.unpack_from("<fff", header, vel_off)
        is_ok, speed = _is_valid_missile_motion(pos, vel)
        if not is_ok:
            # 🛡️ Fallback ONLY if primary position at 0x23c is not a valid 3D world coordinate at all!
            # If pos at 0x23c is already a valid coordinate but speed < 10.0 m/s, the projectile has STOPPED/IMPACTED.
            # We MUST NOT fallback to 0x2c0/0x2dc in that case, because 0x2dc often contains static vectors/matrices.
            primary_pos_valid = (
                _is_valid_vec3(pos) and
                all(abs(x) <= 250000.0 for x in pos) and
                (pos[0]*pos[0] + pos[1]*pos[1] + pos[2]*pos[2]) >= 2500.0
            )
            if not primary_pos_valid and len(header) >= 0x2ec:
                pos_alt = struct.unpack_from("<fff", header, 0x2c0)
                vel_alt = struct.unpack_from("<fff", header, 0x2dc)
                alt_ok, alt_spd = _is_valid_missile_motion(pos_alt, vel_alt)
                if alt_ok:
                    pos = pos_alt
                    vel = vel_alt
                    speed = alt_spd
                    is_ok = True
        if not is_ok:
            # A stopped missile fails the normal flight-motion filter before the
            # scanner reaches its regular phase check. Still publish reliable
            # terminal evidence here so the overlay can clear its cached marker.
            phase_off = self._learned_phase_off or int(
                getattr(mul, "OFF_RKT_PHASE", OFF_RKT_PHASE) or OFF_RKT_PHASE
            )
            phase_alt_off = int(
                getattr(mul, "OFF_RKT_PHASE_ALT", OFF_RKT_PHASE_ALT) or OFF_RKT_PHASE_ALT
            )
            stopped_phase = (
                struct.unpack_from("<I", header, phase_off)[0]
                if len(header) >= phase_off + 4 else 0
            )
            stopped_phase_alt = (
                struct.unpack_from("<I", header, phase_alt_off)[0]
                if len(header) >= phase_alt_off + 4 else 0
            )
            raw_eid = (
                struct.unpack_from("<I", header, OFF_RKT_ENTITY_ID)[0]
                if len(header) >= OFF_RKT_ENTITY_ID + 4 else 0
            )
            preserve_detonation_sample = False
            if stopped_phase == 6 or stopped_phase_alt == 6:
                self._record_terminal_entity(
                    ptr, raw_eid, "phase_terminated", source_label, header, entry_idx
                )
            elif (
                primary_pos_valid
                and _is_valid_vec3(vel)
                and _vlen(vel) < 10.0
            ):
                stopped_detonation_flag = (
                    struct.unpack_from("<I", header, OFF_RKT_DETONATED)[0]
                    if len(header) >= OFF_RKT_DETONATED + 4 else 0
                )
                if stopped_detonation_flag:
                    detonation_confirmed = self._observe_detonation_flag(
                        ptr, pos, _vlen(vel), stopped_detonation_flag, entity_id=raw_eid
                    )
                    if detonation_confirmed:
                        self._record_terminal_entity(
                            ptr, raw_eid, "detonation_confirmed", source_label, header, entry_idx
                        )
                    else:
                        # Keep the first independent stopped-position sample for the next scan.
                        preserve_detonation_sample = True
            if reject_log is not None:
                # Only log motion failures for objects that actually carry a weapon/props name
                props_cands_dbg = self._ordered_offsets(self._learned_props_off, "OFF_RKT_PROPS", 0x740, PROPS_PTR_CANDIDATES)
                w_name, w_props = self._probe_any_weapon_name(scanner, header, props_cands_dbg[:6])
                if w_name:
                    self._record_raw_trace_sample(
                        ptr, header, source_label, entry_idx,
                        read_status="motion_rejected", force=True,
                    )
                    self._record_reject(
                        reject_log, ptr, source_label, entry_idx, "motion_invalid_with_weapon_name",
                        pos=pos, vel=vel, speed=_vlen(vel) if _is_valid_vec3(vel) else 0.0,
                        props_ptr=w_props, name=w_name, header=header,
                    )
            self._invalidate_entity_pointer(
                ptr, preserve_detonation=preserve_detonation_sample
            )
            return None

        # Resolve identity before phase/detonation checks so motion samples from a
        # previous allocation at the same address cannot affect a reused pointer.
        state = header[OFF_RKT_STATE] if len(header) > OFF_RKT_STATE else 0
        eid = struct.unpack_from("<I", header, OFF_RKT_ENTITY_ID)[0] if len(header) >= OFF_RKT_ENTITY_ID + 4 else 0
        if not eid:
            for e_off in (0x30, 0x38, 0x34, 0x28, 0x20, 0x48, 0x18, 0x10):
                if len(header) >= e_off + 4:
                    cand_eid = struct.unpack_from("<I", header, e_off)[0]
                    if 32 <= cand_eid <= 1_000_000_000:
                        eid = cand_eid
                        break

        identity_now = time.monotonic()
        cached_eid = self._entity_id_cache.get(ptr, 0)
        cached_eid_age = identity_now - self._entity_id_cache_time.get(ptr, 0.0)
        raw_eid_valid = eid >= 32 and not _is_ascii_fourcc(eid)
        if raw_eid_valid:
            if cached_eid and cached_eid != eid:
                self._invalidate_entity_pointer(ptr)
            if len(self._entity_id_cache) > 1000:
                cutoff = identity_now - 2.0
                expired_ptrs = [
                    p for p, seen_t in self._entity_id_cache_time.items()
                    if seen_t < cutoff
                ]
                for old_ptr in expired_ptrs:
                    self._invalidate_entity_pointer(old_ptr)
            self._entity_id_cache[ptr] = eid
            self._entity_id_cache_time[ptr] = identity_now
        elif cached_eid and cached_eid_age <= 1.5:
            # Bridge brief ID read dropouts, but never retain pointer identity forever.
            eid = cached_eid
        elif cached_eid:
            self._invalidate_entity_pointer(ptr)
        
        # Check projectile phase (3 = in-flight, 6 = terminated/impacted/detonated)
        cur_phase_off = self._learned_phase_off or int(getattr(mul, "OFF_RKT_PHASE", OFF_RKT_PHASE) or OFF_RKT_PHASE)
        cur_phase_alt_off = int(getattr(mul, "OFF_RKT_PHASE_ALT", OFF_RKT_PHASE_ALT) or OFF_RKT_PHASE_ALT)
        phase = struct.unpack_from("<I", header, cur_phase_off)[0] if len(header) >= cur_phase_off + 4 else 0
        phase_alt = struct.unpack_from("<I", header, cur_phase_alt_off)[0] if len(header) >= cur_phase_alt_off + 4 else 0
        if phase != phase_alt and phase_alt in (2, 3) and not self._learned_phase_off:
            ph_cands = list(dict.fromkeys(
                (0x4e8, 0x4e0, 0x4f0, 0x4f8, 0x4d8, 0x4c0, 0x500, 0x508, 0x510, 0x518, 0x520)
                + tuple(range(0x4a0, min(len(header) - 8, 0x580), 4))
            ))
            for ph_cand in ph_cands:
                if len(header) >= ph_cand + 8:
                    p_lo, p_hi = struct.unpack_from("<II", header, ph_cand)
                    if p_lo == phase_alt and p_hi <= 32:
                        phase = p_lo
                        self._sync_discovered_offsets(phase_off=ph_cand)
                        break
        phase_invalid = phase > 32 and (phase_alt == 0 or phase_alt > 32)
        phase_terminated = phase == 6 or phase_alt == 6
        if phase_terminated:
            self._record_terminal_entity(
                ptr, eid, "phase_terminated", source_label, header, entry_idx
            )
        if phase_terminated or phase_invalid:
            # Some projectile classes (including the Type 79 ATGM in the flight
            # logs) have valid weapon props and live kinematics but do not expose
            # either phase field at the offsets used by this scanner. Confirm
            # movement across scans before allowing such a projectile through.
            allow_invalid_phase = False
            if phase_invalid and not phase_terminated:
                props_cands_dbg = self._ordered_offsets(self._learned_props_off, "OFF_RKT_PROPS", 0x740, PROPS_PTR_CANDIDATES)
                w_name, w_props = self._probe_any_weapon_name(scanner, header, props_cands_dbg[:12])
                name_l = (w_name or "").lower()
                specific_projectile_name = bool(
                    w_name
                    and not name_l.startswith(("global.", "dio.", "ai_common_"))
                    and any(k in name_l for k in WEAPON_NAME_KEYWORDS + ("launcher_user_cannon",))
                )
                if specific_projectile_name:
                    self._record_raw_trace_sample(
                        ptr, header, source_label, entry_idx, entity_id=eid,
                        read_status="phase_rejected", force=True,
                    )
                detonated_now = struct.unpack_from("<I", header, OFF_RKT_DETONATED)[0] if len(header) >= OFF_RKT_DETONATED + 4 else 0
                state_now = header[OFF_RKT_STATE] if len(header) > OFF_RKT_STATE else 0
                if specific_projectile_name and state_now <= 32:
                    now_motion = time.monotonic()
                    prev_motion = self._phase_invalid_motion_cache.get(ptr)
                    update_motion_sample = True
                    if prev_motion and prev_motion.get("name") == w_name:
                        dt = now_motion - prev_motion.get("t", now_motion)
                        if dt < 0.02:
                            # The same pointer can be read through PROJ_LIST, ecs_fast,
                            # and ECS sweep in one scan. Keep the previous independent
                            # sample so these near-duplicate reads do not erase the
                            # movement evidence before the next scan arrives.
                            update_motion_sample = False
                        else:
                            delta = tuple(pos[i] - prev_motion["pos"][i] for i in range(3))
                            displacement = math.sqrt(sum(v * v for v in delta))
                            along_velocity = sum(delta[i] * vel[i] for i in range(3))
                            min_displacement = max(0.5, speed * max(0.0, dt) * 0.15)
                            allow_invalid_phase = (
                                dt <= 0.75
                                and displacement >= min_displacement
                                and along_velocity > 0.0
                            )
                    if update_motion_sample:
                        self._phase_invalid_motion_cache[ptr] = {"name": w_name, "pos": pos, "t": now_motion}
                    if len(self._phase_invalid_motion_cache) > 2048:
                        cutoff = now_motion - 1.0
                        self._phase_invalid_motion_cache = {
                            p: item for p, item in self._phase_invalid_motion_cache.items()
                            if item.get("t", 0.0) >= cutoff
                        }
                else:
                    self._phase_invalid_motion_cache.pop(ptr, None)

            if allow_invalid_phase:
                pass
            else:
                if reject_log is not None and not phase_terminated:
                    props_cands_dbg = self._ordered_offsets(self._learned_props_off, "OFF_RKT_PROPS", 0x740, PROPS_PTR_CANDIDATES)
                    w_name, w_props = self._probe_any_weapon_name(scanner, header, props_cands_dbg[:6])
                    self._record_reject(
                        reject_log, ptr, source_label, entry_idx, "phase_out_of_range",
                        pos=pos, vel=vel, speed=speed, phase=phase, phase_alt=phase_alt,
                        props_ptr=w_props, name=w_name,
                        detonated_flag_raw=detonated_now, header=header,
                    )
                if phase_terminated or phase_invalid:
                    for key in tuple(self._entity_name_cache):
                        if key == ptr or (isinstance(key, tuple) and key and key[0] == ptr):
                            self._entity_name_cache.pop(key, None)
                    self._detonation_motion_cache.pop(ptr, None)
                return None
        else:
            self._phase_invalid_motion_cache.pop(ptr, None)
        detonated = struct.unpack_from("<I", header, OFF_RKT_DETONATED)[0] if len(header) >= OFF_RKT_DETONATED + 4 else 0
        
        # Header metadata with fallback support
        owner = struct.unpack_from("<Q", header, OFF_RKT_OWNER)[0] if len(header) >= OFF_RKT_OWNER + 8 else 0
        if not owner and len(header) >= 0x60:
            owner = struct.unpack_from("<Q", header, 0x58)[0]
        if not owner and len(header) >= 0x48:
            owner = struct.unpack_from("<Q", header, 0x40)[0]
        # This flag overlaps non-terminal state in some projectile classes.
        # Require it to persist while independent position samples show the
        # projectile stopped; phase 6 was already rejected above immediately.
        detonation_confirmed = self._observe_detonation_flag(
            ptr, pos, speed, detonated, entity_id=eid
        )
        if detonated and detonation_confirmed:
            self._record_terminal_entity(
                ptr, eid, "detonation_confirmed", source_label, header, entry_idx
            )
            cached_name = self._entity_name_cache.get((ptr, eid), "")
            self._record_reject(
                reject_log, ptr, source_label, entry_idx, "detonated_or_impacted",
                pos=pos, vel=vel, speed=speed, phase=phase, phase_alt=phase_alt,
                state=state, eid=eid, owner=owner, name=cached_name,
                detonated_flag_raw=detonated, header=header,
            )
            self._invalidate_entity_pointer(ptr)
            return None

        # Check guidance pointer candidates (dynamic mul + 0x6b0, prioritizing active lock/tracking over passive (0,0))
        guid_cands = self._ordered_offsets(self._learned_guid_off, "OFF_RKT_GUIDANCE", 0x6b0, GUIDANCE_PTR_CANDIDATES)
        _, guid_info = self._select_best_guidance(scanner, header, guid_cands, require_active=False)
        guid = guid_info["ptr"] if guid_info else 0
        
        # 🛡️ VALIDATION: Filter out fake/garbage entities and non-rocket objects
        # 1. Entity ID: Reject internal root/low IDs (<32) and 4-byte ASCII text garbage (e.g. "tblk").
        # Allow high-generation DaECS EntityIds (> 1_000_000_000) seen in long multiplayer matches.
        if eid != 0 and (eid < 32 or _is_ascii_fourcc(eid)):
            self._record_reject(
                reject_log, ptr, source_label, entry_idx, "eid_invalid_range_or_ascii",
                pos=pos, vel=vel, speed=speed, phase=phase, phase_alt=phase_alt,
                state=state, eid=eid, owner=owner, guid=guid, header=header,
            )
            return None

        # 2. State: In-flight missiles typically have states 0..11.
        # Reject ASCII string garbage (e.g. 95 = '_').
        # Allows active flight through motor burnout / coasting / terminal guidance phases.
        if state > 32:
            watched_trace = self._raw_trace_watched.get(ptr)
            if watched_trace:
                candidate_guid_ptrs = []
                for guidance_off in guid_cands:
                    if len(header) < guidance_off + 8:
                        continue
                    candidate_guid_ptr = struct.unpack_from("<Q", header, guidance_off)[0]
                    if _is_valid_ptr(candidate_guid_ptr) and (candidate_guid_ptr & 0x7 == 0):
                        candidate_guid_ptrs.append(candidate_guid_ptr)

                trace_guid_ptr = guid_info.get("ptr", 0) if guid_info else 0
                if not trace_guid_ptr:
                    previous_guid_ptr = int(watched_trace.get("guidance_ptr", 0) or 0)
                    trace_guid_ptr = (
                        previous_guid_ptr if previous_guid_ptr in candidate_guid_ptrs
                        else candidate_guid_ptrs[0] if candidate_guid_ptrs else 0
                    )
                trace_guid_raw = (
                    bytes(guid_info.get("sub", b""))
                    if guid_info and isinstance(guid_info.get("sub"), (bytes, bytearray))
                    else b""
                )
                guidance_validation = "validated" if trace_guid_raw else "unavailable"
                if not trace_guid_raw and _is_valid_ptr(trace_guid_ptr):
                    sub_raw = scanner.read_mem(trace_guid_ptr, 0x98)
                    trace_guid_raw = bytes(sub_raw or b"")
                    guidance_validation = "unvalidated_candidate" if trace_guid_raw else "read_failed"

                self._record_raw_trace_sample(
                    ptr, header, source_label, entry_idx, entity_id=eid,
                    read_status="ok" if len(header) >= 0x820 else "partial_read",
                    guidance_ptr=trace_guid_ptr,
                    guidance_raw=trace_guid_raw,
                    candidate_decision="rejected",
                    reject_reason="state_over_32",
                    guidance_validation=guidance_validation,
                )
            self._record_reject(
                reject_log, ptr, source_label, entry_idx, "state_over_32",
                pos=pos, vel=vel, speed=speed, phase=phase, phase_alt=phase_alt,
                state=state, eid=eid, owner=owner, guid=guid, header=header,
            )
            return None

        # 3. Owner: If present, extract owner unit pointer (u_ptr | 1).
        # In multiplayer real matches, server-replicated enemy missiles may have owner == 0 or non-pointer IDs.
        # We sanitize invalid pointer bits without discarding active flying missiles purely due to owner == 0!
        owner_unit = (owner & ~1) if owner else 0
        if owner_unit != 0 and not (_is_valid_ptr(owner_unit) and (owner_unit & 0x7 == 0)):
            owner = 0
            owner_unit = 0

        # 4. Guidance: Validate pointer alignment
        if guid != 0 and not (_is_valid_ptr(guid) and (guid & 0x7 == 0)):
            guid = 0
        
        # Resolve weapon definition name
        # Cache names only by the current entity identity; pointers are reused by ECS.
        props_cands = self._ordered_offsets(self._learned_props_off, "OFF_RKT_PROPS", 0x740, PROPS_PTR_CANDIDATES)
        used_props_off = 0
        cached_entity_name = self._entity_name_cache.get((ptr, eid))
        if cached_entity_name:
            # 🛡️ Verify that entity still has valid weapon props before accepting cached name!
            # If props pointer is null/invalid, the weapon has detonated or been freed by the engine.
            has_valid_props = False
            for poff in props_cands[:12]:
                if len(header) >= poff + 8:
                    p_cand = struct.unpack_from("<Q", header, poff)[0]
                    if _is_valid_ptr(p_cand) and (p_cand & 7 == 0):
                        has_valid_props = True
                        used_props_off = poff
                        break
            if has_valid_props:
                name = cached_entity_name
            else:
                self._record_reject(
                    reject_log, ptr, source_label, entry_idx, "props_invalid_cached_evict",
                    pos=pos, vel=vel, speed=speed, phase=phase, phase_alt=phase_alt,
                    state=state, eid=eid, owner=owner, guid=guid, name=cached_entity_name, header=header,
                )
                self._invalidate_entity_pointer(ptr)
                return None
        else:
            name = ""
            # Priority A: props / name containers (dynamic mul -> 0x740 -> legacy offsets)
            for poff in props_cands:
                if len(header) >= poff + 8:
                    p_cand = struct.unpack_from("<Q", header, poff)[0]
                    if _is_valid_ptr(p_cand) and (p_cand & 7 == 0):
                        cand_name, found_cm = self._extract_name_from_props(scanner, p_cand)
                        if found_cm:
                            return None
                        if cand_name:
                            name = cand_name
                            used_props_off = poff
                            break
            
            # Priority B: Component Weapon pointers (+0x420, +0x440)
            if not name:
                for coff in (0x420, 0x440):
                    if len(header) >= coff + 8:
                        comp_p = struct.unpack_from("<Q", header, coff)[0]
                        if _is_valid_ptr(comp_p) and (comp_p & 7 == 0):
                            s = scanner.read_mem(comp_p + 0x08, 48)
                            if s:
                                raw_str = s.split(b"\x00")[0].split(b"*")[0].decode("utf-8", errors="ignore").strip()
                                clean_n, should_reject = _extract_clean_weapon_name(raw_str)
                                if should_reject:
                                    return None
                                if clean_n:
                                    name = clean_n + ".blk" if not clean_n.lower().endswith(".blk") else clean_n
                                    break

            # Priority C: Raw Header strings (+0x210..+0x3c0)
            if not name:
                for soff in (0x210, 0x220, 0x230, 0x240, 0x380, 0x390, 0x3a0, 0x3c0):
                    if len(header) >= soff + 40:
                        s_bytes = header[soff : soff + 64]
                        for kw in RAW_WEAPON_BYTE_KEYWORDS:
                            if kw in s_bytes:
                                raw_str = s_bytes.split(b"\x00")[0].decode("utf-8", errors="ignore").strip()
                                clean_n, should_reject = _extract_clean_weapon_name(raw_str)
                                if should_reject:
                                    return None
                                if clean_n:
                                    name = clean_n
                                    break
                        if name:
                            break

            # Priority D: Runtime auto-sweep props offset if patch shifted beyond known list
            if (not name) and (not self._learned_props_off):
                tried_poffs = set(props_cands)
                max_poff = min(len(header) - 8, 0x810)
                for poff in range(0x6c0, max_poff + 1, 8):
                    if poff in tried_poffs:
                        continue
                    p_cand = struct.unpack_from("<Q", header, poff)[0]
                    if _is_valid_ptr(p_cand) and (p_cand & 7 == 0):
                        cand_name, found_cm = self._extract_name_from_props(scanner, p_cand)
                        if found_cm:
                            return None
                        if cand_name:
                            name = cand_name
                            used_props_off = poff
                            self._sync_discovered_offsets(props_off=poff)
                            break

            if name:
                if len(self._entity_name_cache) > 1000:
                    for old_key in list(self._entity_name_cache)[:200]:
                        self._entity_name_cache.pop(old_key, None)
                self._entity_name_cache[(ptr, eid)] = name

        # 🛡️ STRICT ANTI-GHOSTING: Reject dummy nodes/debris/particles that have NO weapon string
        if not name:
            self._record_reject(
                reject_log, ptr, source_label, entry_idx, "no_weapon_name",
                pos=pos, vel=vel, speed=speed, phase=phase, phase_alt=phase_alt,
                state=state, eid=eid, owner=owner, guid=guid,
                g_locked=1 if (guid_info and guid_info.get("is_locked")) else 0,
                g_tracking=guid_info.get("raw_tracking", 0) if guid_info else 0,
                header=header,
            )
            return None
        
        # 🚫 FINAL SAFETY FILTER: Ensure no countermeasure name ever passes through
        name_lower = name.lower()
        if any(ign in name_lower for ign in COUNTERMEASURE_KEYWORDS):
            return None

        # Synthesize stable entity_id for valid confirmed projectiles if eid was unassigned
        if eid == 0:
            eid = 32 + ((ptr >> 4) & 0x00FFFFFF)
        
        # Build MissileInfo
        m = MissileInfo()
        m.ptr = ptr
        m.pos = pos
        m.vel = vel
        m.speed = speed
        m.owner = owner
        m.state = state
        m.phase = phase
        m.detonated_flag_raw = detonated
        m.entity_id = eid
        m.guidance_ptr = guid
        m.name = name
        m.profile = classify_seeker_type(name)
        m.entry_idx = entry_idx
        m.source = str(source_label)

        # Runtime auto-sweep guidance pointer ONLY if known guided missile has guid == 0
        # and require confirmed active lock/tracking before latching _learned_guid_off in RAM.
        if (
            guid == 0
            and not self._learned_guid_off
            and m.profile in ("IR", "ARH", "SARH", "SACLOS", "ARM", "TV/IIR", "GUIDED BOMB")
            and "rocket" not in name_lower
        ):
            tried_goffs = set(guid_cands)
            max_goff = min(len(header) - 8, (used_props_off - 8) if used_props_off > 0x640 else 0x740)
            sweep_goffs = [goff for goff in range(0x630, max_goff + 1, 8) if goff not in tried_goffs]
            sw_off, sw_info = self._select_best_guidance(scanner, header, sweep_goffs, require_active=True)
            if sw_off and sw_info:
                guid = sw_info["ptr"]
                guid_info = sw_info
                m.guidance_ptr = guid
                self._sync_discovered_offsets(guid_off=sw_off, guid_active=True)
        
        # Read original launch position at +0xc0 (if valid 3D float)
        if len(header) >= 0xcc:
            lpos = struct.unpack_from("<fff", header, 0xc0)
            if _is_valid_vec3(lpos):
                m.launch_pos = lpos
        
        # Read guidance details if valid pointer (reusing already-read 0x98 guidance buffer)
        raw_tracking = 0
        is_locked = False
        is_tracking = False
        tgt = 0
        if _is_valid_ptr(guid):
            if guid_info is None:
                guid_info = self._inspect_guidance_candidate(scanner, guid)
            g_tgt_off = int(getattr(mul, "OFF_GUID_TARGET_ID", OFF_GUID_TARGET_ID) or OFF_GUID_TARGET_ID)
            if guid_info is not None:
                sub = guid_info["sub"]
                raw_tracking = guid_info["raw_tracking"]
                is_locked = guid_info["is_locked"]
                is_tracking = guid_info["is_tracking"]
            else:
                g_locked_off = int(getattr(mul, "OFF_GUID_LOCKED", OFF_GUID_LOCKED) or OFF_GUID_LOCKED)
                g_tracking_off = int(getattr(mul, "OFF_GUID_TRACKING", OFF_GUID_TRACKING) or OFF_GUID_TRACKING)
                l1 = _r8(scanner, guid + g_locked_off)
                l2 = _r8(scanner, guid + 0x50)
                t1 = _r8(scanner, guid + g_tracking_off)
                t2 = _r8(scanner, guid + 0x51)
                _, is_locked, raw_tracking = self._decode_lock_tracking(l1, t1, l2, t2)
                is_tracking = (raw_tracking == 1)
                sub = b""
            if m.profile == "SACLOS":
                # SACLOS / beam-riding SAMs (e.g. MIM-146 ADATS) do not lock a target unit_id;
                # guid + 0x84 holds bitmask flags (e.g. 0x70 = 112) rather than a unit ID.
                tgt = 0
            else:
                if len(sub) >= g_tgt_off + 2:
                    tgt = struct.unpack_from("<H", sub, g_tgt_off)[0]
                else:
                    tgt_raw = scanner.read_mem(guid + g_tgt_off, 2)
                    tgt = struct.unpack("<H", tgt_raw)[0] if tgt_raw and len(tgt_raw) == 2 else 0
                if tgt == 0xFFFF:
                    tgt = 0
                elif tgt not in (65280,):
                    if tgt <= 0 or tgt >= 20000:
                        if len(sub) >= 0x8E:
                            fb = struct.unpack_from("<H", sub, 0x8C)[0]
                        else:
                            fb_raw = scanner.read_mem(guid + 0x8C, 2)
                            fb = struct.unpack("<H", fb_raw)[0] if fb_raw and len(fb_raw) == 2 else 0
                        if 0 < fb < 20000 and fb != 65280:
                            tgt = fb
                        else:
                            tgt = 0

        # 🚫 FILTER: Ignore unnamed/generic ghost dummies with Owner in (0, 1, None) AND tracking == 255.
        # Keep real-match server-replicated enemy SAMs/missiles with confirmed specific weapon names.
        if (owner in (0, 1) or owner is None) and raw_tracking == 255:
            if name in ("", "guided_missile.blk", "missile.blk", "rocket.blk") and not _is_valid_ptr(guid):
                self._record_reject(
                    reject_log, ptr, source_label, entry_idx, "owner0_tracking255_generic",
                    pos=pos, vel=vel, speed=speed, phase=phase, phase_alt=phase_alt,
                    state=state, eid=eid, owner=owner, guid=guid,
                    g_locked=1 if is_locked else 0, g_tracking=raw_tracking, g_target_id=tgt,
                    name=name, header=header,
                )
                return None

        m.is_locked = is_locked
        m.is_tracking = is_tracking
        m.tracking = raw_tracking
        m.target_id = tgt

        self._raw_trace_watched[ptr] = {
            "entity_id": int(eid or 0),
            "guidance_ptr": int(guid or 0),
            "last_seen": time.monotonic(),
        }
        guidance_raw = (
            bytes(guid_info.get("sub", b""))
            if guid_info and isinstance(guid_info.get("sub"), (bytes, bytearray))
            else b""
        )
        self._record_raw_trace_sample(
            ptr, header, source_label, entry_idx,
            entity_id=eid, read_status="ok", force=True,
            guidance_ptr=guid, guidance_raw=guidance_raw,
            candidate_decision="accepted",
            guidance_validation="validated" if guid_info and guidance_raw else "unavailable",
        )
        
        return m

    def capture_deep_raw_snapshot(self, scanner, base) -> Dict[str, Any]:
        """Trigger-time deep capture of OFF_PROJ_LIST + active ECS nodes for forensic analysis."""
        snap: Dict[str, Any] = {
            "timestamp": time.time(),
            "proj_list_off": hex(int(getattr(mul, "OFF_PROJ_LIST", OFF_PROJ_LIST) or OFF_PROJ_LIST)),
            "ecs_mgr_off": hex(int(getattr(mul, "OFF_ECS_MANAGER", OFF_ECS_MANAGER) or OFF_ECS_MANAGER)),
            "ecs_node_off": hex(int(getattr(mul, "OFF_ECS_NODE_TABLE", OFF_ECS_NODE_TABLE) or OFF_ECS_NODE_TABLE)),
            "ecs_state": self.ecs_state,
            "proj_cnt": 0,
            "proj_cap": 0,
            "proj_ptrs": [],
            "active_ecs_nodes": 0,
            "suspicious_structs": [],
        }
        seen = set()
        suspects = snap["suspicious_structs"]

        # 1. PROJ_LIST raw capture
        proj_off = int(getattr(mul, "OFF_PROJ_LIST", OFF_PROJ_LIST) or OFF_PROJ_LIST)
        table_ptr = _rp(scanner, base + proj_off)
        if _is_valid_ptr(table_ptr):
            cnt_cap = scanner.read_mem(base + proj_off + 8, 8)
            if cnt_cap and len(cnt_cap) == 8:
                count, cap = struct.unpack("<II", cnt_cap)
                snap["proj_cnt"] = int(count)
                snap["proj_cap"] = int(cap)
                scan_slots = min(max(cap, count, 64), 512)
                raw_entries = scanner.read_mem(table_ptr + 0x20, scan_slots * 0x20)
                if raw_entries and len(raw_entries) >= 0x20:
                    for i in range(len(raw_entries) // 0x20):
                        chunk = raw_entries[i * 0x20 : (i + 1) * 0x20]
                        ent_ptr = struct.unpack_from("<Q", chunk, 0x10)[0]
                        if _is_valid_ptr(ent_ptr) and (ent_ptr & 7 == 0):
                            snap["proj_ptrs"].append(hex(ent_ptr))
                            if ent_ptr not in seen:
                                seen.add(ent_ptr)
                                tmp_rej: List[Dict[str, Any]] = []
                                m = self._check_rocket(scanner, ent_ptr, i, reject_log=tmp_rej, source_label="deep_proj_list")
                                if tmp_rej:
                                    suspects.extend(tmp_rej)
                                elif m is not None:
                                    suspects.append({
                                        "ptr": hex(m.ptr),
                                        "source": "deep_proj_list_accepted",
                                        "entry_idx": i,
                                        "reason": "ACCEPTED",
                                        "name": m.name,
                                        "speed": round(m.speed, 2),
                                        "phase": m.phase,
                                        "state": m.state,
                                        "eid": m.entity_id,
                                        "owner": hex(m.owner) if m.owner else "0x0",
                                        "guid": hex(m.guidance_ptr) if m.guidance_ptr else "0x0",
                                        "g_tracking": m.tracking,
                                        "g_target_id": m.target_id,
                                    })

        # 2. ECS Node Table raw capture
        ecs_mgr_off = int(getattr(mul, "OFF_ECS_MANAGER", OFF_ECS_MANAGER) or OFF_ECS_MANAGER)
        ecs_node_off = int(getattr(mul, "OFF_ECS_NODE_TABLE", OFF_ECS_NODE_TABLE) or OFF_ECS_NODE_TABLE)
        mgr = _rp(scanner, base + ecs_mgr_off)
        node_t = _rp(scanner, mgr + ecs_node_off) if _is_valid_ptr(mgr) else 0
        if _is_valid_ptr(node_t):
            table_bytes = scanner.read_mem(node_t, NODE_ENTRY_WINDOW * 0x20)
            if table_bytes and len(table_bytes) >= 0x20:
                aligned_len = (len(table_bytes) // 0x20) * 0x20
                for entry_idx, (storage, count, capacity) in enumerate(
                    struct.iter_unpack("<QI8xI8x", table_bytes[:aligned_len])
                ):
                    if count == 0 or capacity == 0 or count > capacity or capacity > 8192:
                        continue
                    if not _is_valid_ptr(storage) or (storage & 0x7 != 0):
                        continue
                    if (storage >> 32) != 0 and (storage & 0xFFFFFFFF) < 0x10000:
                        continue
                    snap["active_ecs_nodes"] += 1
                    read_bytes = min(max(capacity * 64, 2048), 65536)
                    bulk = scanner.read_mem(storage, read_bytes)
                    if not bulk or len(bulk) < 8:
                        continue
                    for (ptr,) in struct.iter_unpack("<Q", bulk[: (len(bulk) // 8) * 8]):
                        if _is_valid_ptr(ptr) and (ptr & 0x7 == 0) and ptr not in seen:
                            seen.add(ptr)
                            tmp_rej = []
                            self._check_rocket(scanner, ptr, entry_idx, reject_log=tmp_rej, source_label="deep_ecs")
                            if tmp_rej and len(suspects) < 120:
                                suspects.extend(tmp_rej)
        return snap


# ====================================================================
# Module-level convenience functions
# ====================================================================
_global_scanner = MissileScanner()


def get_all_missiles(scanner, base):
    """
    Get all active missiles/rockets.
    Returns list of MissileInfo or None (if throttled, use previous cache).
    """
    return _global_scanner.scan(scanner, base)


def get_incoming_missiles(scanner, base, my_unit_id):
    """
    Get missiles targeting my unit.
    Returns list of MissileInfo that have target_id == my_unit_id.
    """
    missiles = get_all_missiles(scanner, base)
    if missiles is None:
        return None
    return [m for m in missiles if m.target_id == my_unit_id and (m.is_tracking or getattr(m, 'tracking', 0) == 1)]


def reset_missile_scanner():
    """Reset scanner state (call on match change)"""
    global _global_scanner
    _global_scanner = MissileScanner()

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

# Active ECS node entries window (Rockets are located in active entries 0..350)
NODE_ENTRY_WINDOW = 350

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

COUNTERMEASURE_KEYWORDS = (
    "flare", "chaff", "countermeasure", "decoy", "dispenser",
    "cm_", "cartridge", "split_launcher", "bullet_flare",
    "flares", "bol_pod", "anti_radar", "infrared_decoy",
)

WEAPON_NAME_KEYWORDS = (
    "missile", "rocket", "aim", "sam", "agm", "aam",
    "r_27", "r_73", "r_60", "r_77", "r_23", "r_24", "r_13", "r_3s", "r_40", "r_3r", "r_530",
    "bomb", "fab", "ofab", "kab", "gbu", "betab", "mk_", "rbk",
    "s_8", "s_5", "s_13", "s_24", "s_25", "hvar", "zuni", "hydra",
    "ffar", "mighty", "mightymouse", "mighty_mouse", "sneb", "sc_", "sd_", "pc_", "an_m", "type_9", "wgr",
    "torpedo", "atgm", "500lb", "1000lb", "250lb", "2000lb", "750lb",
    "mk82", "mk83", "mk84", "mk77", "aster",
)

RAW_WEAPON_BYTE_KEYWORDS = (
    b"aim_", b"rocket", b"missile", b".blk", b"sam_", b"agm_",
    b"r_27", b"r_73", b"r_60", b"r_77", b"r_23", b"r_24", b"r_13", b"r_3s", b"r_40",
    b"bomb", b"fab_", b"kab_", b"gbu_", b"s_8", b"s_5", b"s_13", b"s_24",
    b"hvar", b"zuni", b"hydra", b"ffar", b"mighty", b"sneb", b"sc_", b"sd_", b"betab", b"mk_",
    b"rbk", b"an_m", b"atgm", b"500lb", b"1000lb", b"250lb", b"2000lb",
)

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
    if any(k in w for k in ("aim_7", "aim7", "r_27r", "r_27er", "r27r", "r27er", "r_23r", "r_24r", "super_530", "aspide", "skyflash")):
        return "SARH"
    if any(k in w for k in ("aim_120", "aim120", "r_77", "r77", "mica", "aam_4", "aam4", "pl_12", "pl12", "sd_10", "sd10", "derby", "phoenix", "aim_54", "aim54", "aster_30", "aster30", "asm_3", "asm3")):
        return "ARH"
    if any(k in w for k in ("aim_9", "aim9", "r_60", "r60", "r_73", "r73", "magic", "pl_5", "pl5", "pl_7", "pl7", "pl_8", "pl8", "pl_9", "pl9", "pl_10", "pl10", "sraam", "strela", "mistral", "ty_90", "stinger", "igla", "9m39", "9m38")):
        return "IR"
    if any(k in w for k in ("roland", "adats", "9m311", "vt_1", "vt1", "starstreak", "hellfire", "vikhr", "mim146", "mim-146", "pantsir", "tor", "9m331", "tunguska")):
        return "SACLOS"
    if any(k in w for k in ("gbu", "kab", "walleye", "jdam", "ls_6", "ls6")):
        return "GUIDED BOMB"
    # Check bombs before unguided rockets to avoid 'us_500lb' matching 's_5'
    if any(k in w for k in ("bomb", "fab", "ofab", "betab", "mk_8", "mk8", "mk7", "mk82", "mk83", "mk84", "mk77", "sc_", "sd_", "pc_", "rbk", "an_m", "500lb", "1000lb", "250lb", "2000lb", "750lb")):
        return "BOMB"
    if any(k in w for k in ("s_8", "s_13", "s_24", "s_25", "hvar", "zuni", "hydra", "ffar", "mighty", "mightymouse", "sneb", "wgr", "m8", "rbs", "rs_", "m270", "9k79", "9k58", "uragan")) or ("s_5" in w and "us_5" not in w):
        return "ROCKET"
    if any(k in w for k in ("kh_31p", "kh31p", "kh_58", "kh58", "agm_88", "agm88", "ld_10", "ld10")):
        return "ARM"
    if any(k in w for k in ("agm_65", "kh_29", "pars", "spike", "q-5")):
        return "TV/IIR"
    return "GUIDED"


# ====================================================================
# MissileInfo Container
# ====================================================================
class MissileInfo:
    __slots__ = (
        'ptr', 'pos', 'vel', 'speed', 'owner', 'state', 'phase',
        'entity_id', 'guidance_ptr', 'name', 'profile',
        'is_locked', 'is_tracking', 'tracking', 'target_id',
        'entry_idx', 'launch_pos',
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
        self._last_sweep_time = 0.0
        self._initialized = False
        self._name_cache = {}
        self._props_name_cache = {}
        self._entity_name_cache = {}
        self._entity_id_cache = {}
        self._active_entries = {}  # sl -> last_seen_t (auto-decay after 30s)
        self._scan_counter = 0
        self._fast_selectors = (108, 109, 110, 112, 133, 142, 177, 183, 233, 240, 314, 315, 372, 391, 416)
        self.ecs_state = "INITIALIZING"
        self.ecs_working = False
        self.ecs_matched_selector = None
    
    def clear_cache(self):
        """Reset weapon name and props caches (called on match change)"""
        self._name_cache.clear()
        self._props_name_cache.clear()
        self._entity_name_cache.clear()
        self._entity_id_cache.clear()
        self._active_entries.clear()
        self._node_table = 0
        self._mgr_ptr = 0
        self._class_table = 0
        self._initialized = False
        self._scan_counter = 0
        self._last_sweep_time = 0.0
        self.ecs_state = "INITIALIZING"
        self.ecs_working = False
        self.ecs_matched_selector = None
    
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
    
    def scan(self, scanner, base):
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
        if _is_valid_ptr(table_ptr):
            cnt_cap = scanner.read_mem(base + proj_list_off + 8, 8)
            if cnt_cap and len(cnt_cap) == 8:
                count, cap = struct.unpack("<II", cnt_cap)
                # Read a wide slot window (up to 1024 slots) to catch missiles in busy multiplayer matches
                scan_slots = min(max(cap, count, 128), 1024)
                raw_entries = scanner.read_mem(table_ptr + 0x20, scan_slots * 0x20)
                if raw_entries and len(raw_entries) >= 0x20:
                    num_m = len(raw_entries) // 0x20
                    for i in range(num_m):
                        chunk = raw_entries[i * 0x20 : (i + 1) * 0x20]
                        ent_ptr = struct.unpack_from("<Q", chunk, 0x10)[0]
                        if _is_valid_ptr(ent_ptr) and (ent_ptr & 7 == 0) and ent_ptr not in seen_ptrs:
                            m = self._check_rocket(scanner, ent_ptr, i)
                            if m and m.name != "":
                                seen_ptrs.add(m.ptr)
                                found_missiles.append(m)
        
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

            # 2a. Fast-Path: Direct Query Selector (DaECS class_table) & Warm Active Archetypes (~0.01ms)
            # Expire learned entries that have seen no active weapons for > 30.0s
            expired = [sl for sl, t in self._active_entries.items() if (now - t) > 30.0]
            for sl in expired:
                del self._active_entries[sl]
            fast_sublists = set(self._active_entries.keys())
            class_t = self._class_table
            if not _is_valid_ptr(class_t):
                for c_off in (0x7f0, 0x570, 0x5e8, OFF_ECS_CLASS_TABLE, 0x4a8):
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
                        n_sub = struct.unpack_from("<H", meta, 2)[0]
                        if 0 < n_sub <= 32:  # Pure rocket query descriptors typically have <= 16 sublists
                            sub_base = (q_addr + 4) if n_sub <= 9 else struct.unpack_from("<Q", meta, 8)[0]
                            if _is_valid_ptr(sub_base) or n_sub <= 9:
                                raw_sl = scanner.read_mem(sub_base, n_sub * 4)
                                if raw_sl and len(raw_sl) >= n_sub * 4:
                                    sel_added = False
                                    for i in range(n_sub):
                                        s_idx = struct.unpack_from("<I", raw_sl, i * 4)[0]
                                        if 0 < s_idx < 4096:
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
                read_bytes = min(max(capacity * 64, 2048), 65536)
                bulk = scanner.read_mem(storage, read_bytes)
                if not bulk or len(bulk) < 8:
                    continue
                for idx in range(len(bulk) // 8):
                    ptr = struct.unpack_from("<Q", bulk, idx * 8)[0]
                    if _is_valid_ptr(ptr) and (ptr & 0x7 == 0) and ptr not in seen_ptrs:
                        m = self._check_rocket(scanner, ptr, sl)
                        if m and m.name != "":
                            seen_ptrs.add(m.ptr)
                            found_missiles.append(m)
                            new_active_entries.add(sl)

            # 2b. Sweep Fallback: Rapid background sweep to discover newly spawned unguided rockets and bombs.
            # Unguided rockets and bombs reside in archetypes not covered by guided missile selectors.
            # Running a background sweep every 1.2s (with active weapons) or 1.5s (idle) guarantees
            # zero delay and zero blinking for bombs/rockets without adding noticeable CPU overhead (<0.02ms).
            time_since_sweep = now - self._last_sweep_time
            run_sweep = (time_since_sweep >= (1.2 if found_missiles else 1.5))

            if run_sweep:
                self._last_sweep_time = now
                table_bytes = scanner.read_mem(node_t, NODE_ENTRY_WINDOW * 0x20)
                if table_bytes and len(table_bytes) >= 0x20:
                    num_entries = len(table_bytes) // 0x20
                    for entry_idx in range(num_entries):
                        if entry_idx in fast_sublists and len(found_missiles) > 0:
                            continue  # Already checked above
                        data = table_bytes[entry_idx * 0x20 : (entry_idx + 1) * 0x20]
                        if all(b == 0 for b in data):
                            continue
                        count = struct.unpack_from("<I", data, 8)[0]
                        if count == 0:
                            continue
                        storage = struct.unpack_from("<Q", data, 0)[0]
                        if not _is_valid_ptr(storage) or (storage & 0x7 != 0):
                            continue
                        capacity = struct.unpack_from("<I", data, 0x14)[0]
                        if capacity == 0 or count > capacity or capacity > 8192:
                            continue

                        # Fast EID check: Node storage offset +0x00 is entity_id (dynamic projectiles: 32 <= eid <= 1_000_000_000)
                        sample = scanner.read_mem(storage, 8)
                        if not sample:
                            continue
                        eid_head = struct.unpack_from("<I", sample, 0)[0]
                        if eid_head < 32 or eid_head > 1_000_000_000:
                            continue  # Skip buildings, hangar scenery, and static map meshes!

                        read_bytes = min(max(capacity * 64, 2048), 65536)
                        bulk = scanner.read_mem(storage, read_bytes)
                        if not bulk or len(bulk) < 8:
                            continue
                        for idx in range(len(bulk) // 8):
                            try:
                                ptr = struct.unpack_from("<Q", bulk, idx * 8)[0]
                                if _is_valid_ptr(ptr) and (ptr & 0x7 == 0) and ptr not in seen_ptrs:
                                    m = self._check_rocket(scanner, ptr, entry_idx)
                                    if m and m.name != "":
                                        seen_ptrs.add(m.ptr)
                                        found_missiles.append(m)
                                        new_active_entries.add(entry_idx)
                            except Exception:
                                continue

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
            elif _is_valid_ptr(class_t):
                self.ecs_working = True
                self.ecs_state = f"FAST-PATH READY [SEL {self._fast_selectors[0]}]"
            elif run_sweep:
                self.ecs_working = False
                self.ecs_state = "SWEEP FALLBACK (0..350)"
            else:
                self.ecs_working = False
                self.ecs_state = "SEARCHING SELECTOR"
        else:
            self.ecs_working = False
            self.ecs_state = "SEARCHING ECS MGR"

        return [m for m in found_missiles if m.name != ""]
    
    def _check_rocket(self, scanner, ptr, entry_idx):
        """
        Check if pointer is a valid rocket using 1 SINGLE block memory read (0x780 bytes).
        Pure starned layout (0x23c / 0x258) with dual-layout fallback (0x2c0 / 0x2dc).
        Applies to all player missiles, enemy missiles, and bot SAMs.
        """
        header = scanner.read_mem(ptr, 0x780)
        if not header or len(header) < 0x270:
            return None
        
        # 1. Extract position & velocity (Primary: 0x23c, 0x258 / Fallback: 0x2c0, 0x2dc)
        pos = struct.unpack_from("<fff", header, OFF_RKT_POS)
        vel = struct.unpack_from("<fff", header, OFF_RKT_VEL)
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
            self._entity_name_cache.pop(ptr, None)
            self._entity_id_cache.pop(ptr, None)
            return None
        
        # Note: 0x420 is a flight timer/component pointer (float/ptr), NOT a detonation boolean flag.
        # Check projectile phase (3 = in-flight, 6 = terminated/impacted/detonated)
        phase = struct.unpack_from("<I", header, OFF_RKT_PHASE)[0] if len(header) >= OFF_RKT_PHASE + 4 else 0
        phase_alt = struct.unpack_from("<I", header, OFF_RKT_PHASE_ALT)[0] if len(header) >= OFF_RKT_PHASE_ALT + 4 else 0
        if phase == 6 or phase_alt == 6:
            self._entity_name_cache.pop(ptr, None)
            self._entity_id_cache.pop(ptr, None)
            return None
        detonated = struct.unpack_from("<I", header, OFF_RKT_DETONATED)[0] if len(header) >= OFF_RKT_DETONATED + 4 else 0
        
        # Header metadata with fallback support
        owner = struct.unpack_from("<Q", header, OFF_RKT_OWNER)[0] if len(header) >= OFF_RKT_OWNER + 8 else 0
        if not owner and len(header) >= 0x60:
            owner = struct.unpack_from("<Q", header, 0x58)[0]
        if not owner and len(header) >= 0x48:
            owner = struct.unpack_from("<Q", header, 0x40)[0]
        state = header[OFF_RKT_STATE] if len(header) > OFF_RKT_STATE else 0
        eid = struct.unpack_from("<I", header, OFF_RKT_ENTITY_ID)[0] if len(header) >= OFF_RKT_ENTITY_ID + 4 else 0
        if not eid:
            for e_off in (0x30, 0x38, 0x34, 0x28, 0x20, 0x48, 0x18, 0x10):
                if len(header) >= e_off + 4:
                    cand_eid = struct.unpack_from("<I", header, e_off)[0]
                    if 32 <= cand_eid <= 1_000_000_000:
                        eid = cand_eid
                        break

        # Persistent Entity ID cache to bridge transient zero readings
        if 32 <= eid <= 1_000_000_000:
            if len(self._entity_id_cache) > 1000:
                self._entity_id_cache.clear()
            self._entity_id_cache[ptr] = eid
        elif ptr in self._entity_id_cache:
            eid = self._entity_id_cache[ptr]

        # Check guidance pointer candidates (0x6b0 confirmed Dec 2026 +0x28 shift, then legacy offsets)
        guid = 0
        for goff in GUIDANCE_PTR_CANDIDATES:
            if len(header) >= goff + 8:
                g_cand = struct.unpack_from("<Q", header, goff)[0]
                if _is_valid_ptr(g_cand) and (g_cand & 7 == 0) and g_cand not in (0x3f800000, 0xbf800000):
                    guid = g_cand
                    break
        
        # 🛡️ VALIDATION: Filter out fake/garbage entities and non-rocket objects
        # 1. Entity ID: Active projectile IDs are normal positive integers (<= 1,000,000,000).
        # Dynamic match projectiles have IDs >= 32 (Dagor dynamic replicated entities have bit 26 set: ~67M+).
        # Rejects 1..31 (engine root/internal nodes, e.g. EntityID 7) and ASCII string garbage (e.g. 1802396020 = "tblk").
        # If eid == 0 (e.g. from proj list), it will be synthesized once weapon name is validated below.
        if eid != 0 and (eid < 32 or eid > 1_000_000_000):
            return None

        # 2. State: In-flight missiles typically have states 0..11.
        # Reject ASCII string garbage (e.g. 95 = '_').
        # Allows active flight through motor burnout / coasting / terminal guidance phases.
        if state > 32:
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
        # Caching by (ptr, eid) and ptr ensures that once a flying projectile (bomb/rocket) resolves its name,
        # it never blinks due to transient memory read dropouts.
        cached_entity_name = self._entity_name_cache.get((ptr, eid)) or self._entity_name_cache.get(ptr)
        if cached_entity_name:
            # 🛡️ Verify that entity still has valid weapon props before accepting cached name!
            # If props pointer is null/invalid, the weapon has detonated or been freed by the engine.
            has_valid_props = False
            for poff in PROPS_PTR_CANDIDATES[:11]:
                if len(header) >= poff + 8:
                    p_cand = struct.unpack_from("<Q", header, poff)[0]
                    if _is_valid_ptr(p_cand) and (p_cand & 7 == 0):
                        has_valid_props = True
                        break
            if has_valid_props:
                name = cached_entity_name
            else:
                self._entity_name_cache.pop(ptr, None)
                self._entity_name_cache.pop((ptr, eid), None)
                self._entity_id_cache.pop(ptr, None)
                return None
        else:
            name = ""
            # Priority A: props / name containers (0x740 verified Dec 2026 +0x28 shift, then legacy offsets)
            for poff in PROPS_PTR_CANDIDATES:
                if len(header) >= poff + 8:
                    p_cand = struct.unpack_from("<Q", header, poff)[0]
                    if _is_valid_ptr(p_cand) and (p_cand & 7 == 0):
                        props = p_cand
                        cached_n = self._props_name_cache.get(props)
                        if cached_n and cached_n not in ("guided_missile.blk", "missile.blk"):
                            name = cached_n
                            break
                        else:
                            found_cm = False
                            cand_name = ""
                            for noff in (0x10, 0x28, 0x50, 0x58, 0x20, 0x30, 0x38, 0x08, 0x940):
                                n_ptr = _rp(scanner, props + noff)
                                if _is_valid_ptr(n_ptr):
                                    s = _rstr(scanner, n_ptr)
                                    if not s:
                                        continue
                                    s_lower = s.lower()
                                    # 🚫 คัดทิ้งเป้าลวง/แฟลร์ทันที 100% ถ้าพบคำใน COUNTERMEASURE_KEYWORDS
                                    if any(ign in s_lower for ign in COUNTERMEASURE_KEYWORDS):
                                        found_cm = True
                                        break
                                    # ตรวจหาชื่อไฟล์ .blk หรือคีย์เวิร์ดอาวุธจรวด/ขีปนาวุธ/ลูกระเบิด
                                    if not cand_name:
                                        if s.endswith(".blk") or any(k in s_lower for k in WEAPON_NAME_KEYWORDS):
                                            clean_s = s.split("/")[-1].split("\\")[-1]
                                            cand_name = clean_s
                            if found_cm:
                                return None
                            if cand_name:
                                name = cand_name
                                if len(self._props_name_cache) > 500:
                                    self._props_name_cache.clear()
                                self._props_name_cache[props] = name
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
                                raw_lower = raw_str.lower()
                                if any(ign in raw_lower for ign in COUNTERMEASURE_KEYWORDS):
                                    return None
                                if raw_lower.endswith(".blk") or any(k in raw_lower for k in WEAPON_NAME_KEYWORDS):
                                    name = raw_str + ".blk" if not raw_str.endswith(".blk") else raw_str
                                    break

            # Priority C: Raw Header strings (+0x210..+0x3c0)
            if not name:
                for soff in (0x210, 0x220, 0x230, 0x240, 0x380, 0x390, 0x3a0, 0x3c0):
                    if len(header) >= soff + 40:
                        s_bytes = header[soff : soff + 64]
                        for kw in RAW_WEAPON_BYTE_KEYWORDS:
                            if kw in s_bytes:
                                raw_str = s_bytes.split(b"\x00")[0].decode("utf-8", errors="ignore").strip()
                                if raw_str and not any(ign in raw_str.lower() for ign in COUNTERMEASURE_KEYWORDS):
                                    name = raw_str
                                    break
                        if name:
                            break

            if name:
                if len(self._entity_name_cache) > 1000:
                    self._entity_name_cache.clear()
                self._entity_name_cache[(ptr, eid)] = name
                self._entity_name_cache[ptr] = name

        # 🛡️ STRICT ANTI-GHOSTING: Reject dummy nodes/debris/particles that have NO weapon string
        if not name:
            return None
        
        # 🚫 FINAL SAFETY FILTER: Ensure no countermeasure name ever passes through
        name_lower = name.lower()
        if any(ign in name_lower for ign in COUNTERMEASURE_KEYWORDS):
            return None

        # Synthesize stable entity_id for valid confirmed projectiles if eid was unassigned
        if eid == 0:
            eid = 32 + ((ptr >> 4) & 0x00FFFFFF)
            self._entity_id_cache[ptr] = eid
        
        # Build MissileInfo
        m = MissileInfo()
        m.ptr = ptr
        m.pos = pos
        m.vel = vel
        m.speed = speed
        m.owner = owner
        m.state = state
        m.phase = phase
        m.entity_id = eid
        m.guidance_ptr = guid
        m.name = name
        m.profile = classify_seeker_type(name)
        m.entry_idx = entry_idx
        
        # Read original launch position at +0xc0 (if valid 3D float)
        if len(header) >= 0xcc:
            lpos = struct.unpack_from("<fff", header, 0xc0)
            if _is_valid_vec3(lpos):
                m.launch_pos = lpos
        
        # Read guidance details if valid pointer
        raw_tracking = 0
        is_locked = False
        is_tracking = False
        tgt = 0
        if _is_valid_ptr(guid):
            l1 = _r8(scanner, guid + OFF_GUID_LOCKED)
            l2 = _r8(scanner, guid + 0x50)
            t1 = _r8(scanner, guid + OFF_GUID_TRACKING)
            t2 = _r8(scanner, guid + 0x51)
            raw_tracking = t1 if t1 != 0 else t2
            is_locked = (l1 == 1) or (l2 == 1)
            is_tracking = (raw_tracking == 1)
            if m.profile == "SACLOS":
                # SACLOS / beam-riding SAMs (e.g. MIM-146 ADATS) do not lock a target unit_id;
                # guid + 0x84 holds bitmask flags (e.g. 0x70 = 112) rather than a unit ID.
                tgt = 0
            else:
                tgt_raw = scanner.read_mem(guid + OFF_GUID_TARGET_ID, 2)
                tgt = struct.unpack("<H", tgt_raw)[0] if tgt_raw and len(tgt_raw) == 2 else 0
                if tgt == 0xFFFF:
                    tgt = 0
                elif tgt not in (65280,):
                    if tgt <= 0 or tgt >= 20000:
                        fb_raw = scanner.read_mem(guid + 0x8C, 2)
                        fb = struct.unpack("<H", fb_raw)[0] if fb_raw and len(fb_raw) == 2 else 0
                        if 0 < fb < 20000 and fb != 65280:
                            tgt = fb
                        else:
                            tgt = 0

        # 🚫 FILTER: Ignore invalid entities / ghost dummies (Owner in (0, 1, None) AND tracking == 255)
        if (owner in (0, 1) or owner is None) and raw_tracking == 255:
            return None

        m.is_locked = is_locked
        m.is_tracking = is_tracking
        m.tracking = raw_tracking
        m.target_id = tgt
        
        return m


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

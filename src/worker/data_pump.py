"""
DataPumpWorker — Background thread that pre-fetches game memory and
pre-computes frame data so paintGL() only needs to draw.

Architecture:
    Worker Thread (this)                    Main GUI Thread (paintGL)
    ┌──────────────────────┐  snapshot     ┌──────────────────────┐
    │  read_mem + compute  │ ───────────→  │  read snapshot       │
    │  ~50+ syscalls/frame │   pyqtSignal  │  project + draw      │
    └──────────────────────┘               └──────────────────────┘

The worker owns ALL mutable caches (profile_cache, vel_window, etc.)
so there are no shared-state race conditions.
"""

import math
import time
import struct
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from PyQt5.QtCore import QThread, pyqtSignal

from src.utils.scanner import MemoryScanner
import src.utils.mul as mul
from src.utils.mul import (
    get_cgame_base,
    get_cgame_base_fast,
    get_view_matrix,
    get_all_units,
    get_local_team,
    get_unit_pos,
    get_unit_pos_and_rot,
    get_unit_status,
    get_unit_id,
    get_unit_filter_profile,
    get_unit_detailed_dna,
    get_unit_invulnerable,
    get_unit_is_real_player,
    get_unit_3d_box_data,
    get_unit_bbox,
    get_unit_rotation,
    get_weapon_barrel,
    cleanup_weapon_barrel_cache,
    get_local_axes_from_rotation,
    get_my_air_velocity,
    get_air_velocity,
    AirUnitWatchTracker,
    get_my_air_omega,
    get_sight_compensation_factor,
    world_to_screen,
    is_valid_ptr,
    reset_runtime_caches,
    OFF_UNIT_INFO,
    OFF_UNIT_TEAM,
    OFF_UNIT_STATE,
    OFF_INVUL_TIMER,
    OFF_INVULNERABLE,
    OFF_PLAYER_INFO,
    MANAGER_OFFSET,
    OFF_CAMERA_PTR,
    OFF_VIEW_MATRIX,
)
from src.utils.debug import dprint
from src.utils.missile import MissileScanner
from src.utils.flight_trace_logger import FlightTraceLogger
from src.utils.ammo_family import get_unarmed_ballistic_profile
from src.utils.duplicate_target_tracker import UnitIdentityObservation, read_player_identity_value

_SAM_UNIT_NAME_HINTS = (
    "sam", "pantsir", "roland", "adats", "flarak", "ito", "crotale", "tor",
    "tunguska", "2s6", "strela", "osa", "buk", "kub", "iris", "spyder",
    "nasams", "claws", "aster", "type 81", "type 93", "tan-sam", "tan_sam",
    "stormer", "rapier", "asrad", "lvrbv", "elde", "chaparral", "ozelot",
    "lav-ad", "cs/sa", "hq-17", "hq17", "fb-10", "antelope", "pgz04", "sant",
)
_NON_TRIVIAL_REJECT_REASONS = frozenset((
    "no_weapon_name",
    "motion_invalid_with_weapon_name",
    "phase_out_of_range",
    "state_over_32",
    "eid_invalid_range_or_ascii",
    "owner0_tracking255_generic",
))

# Enable SAM flight logging, including automatic captures and F7 manual dumps.
ENABLE_SAM_FLIGHT_LOGGING = True
F7_RAW_TRACE_PRE_ROLL_S = 5.0
F7_RAW_TRACE_POST_ROLL_S = 2.0


# ---------------------------------------------------------------------------
# Data Transfer Objects (snapshot)
# ---------------------------------------------------------------------------
@dataclass
class TargetSnapshot:
    """Pre-fetched data for a single enemy unit."""
    u_ptr: int = 0
    raw_name: str = ""
    short_name: str = ""
    subclass: str = ""
    family_name: str = ""
    name_key: str = ""
    profile_tag: str = ""
    profile_path: str = ""
    profile_unit_key: str = ""
    reload_val: int = 0
    is_air: bool = False
    pos: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    dist: float = 0.0
    vel: Optional[Tuple[float, float, float]] = None
    is_recon_drone: bool = False
    is_invul: bool = False
    invul_timer: float = 0.0
    is_real_player: bool = True
    unit_id: int = -1
    player_id: Optional[int] = None
    team: int = 0
    state: int = 0

    # Pre-fetched per-target heavy data (avoids re-reading in paintGL)
    box_data: Any = None              # (pos, bmin, bmax, rot) or None
    dynamic_box_source: str = ""
    bmin: Any = None                  # (x,y,z) or None
    bmax: Any = None                  # (x,y,z) or None
    rot: Any = None                   # 9-float tuple or None
    barrel_data: Any = None           # (start, end) or None
    unit_family: Any = None           # pre-calculated unit_family enum

    def __iter__(self):
        """Allows unpacking as a 14-element tuple identical to the legacy target tuple."""
        yield self.u_ptr
        yield self.raw_name
        yield self.reload_val
        yield self.is_air
        yield self.pos
        yield self.dist
        yield self.short_name
        yield self.family_name
        yield self.name_key
        yield self.profile_tag
        yield self.profile_path
        yield self.profile_unit_key
        yield self.vel
        yield self.is_recon_drone

    def __getitem__(self, index):
        return tuple(self)[index]


@dataclass
class FrameSnapshot:
    """All data that paintGL needs for one render frame."""
    timestamp: float = 0.0
    is_valid: bool = False

    # Core engine state
    cgame_base: int = 0
    view_matrix: Any = None

    # My unit
    my_unit: int = 0
    my_unit_id: int = -1
    my_team: int = 0
    my_pos: Optional[Tuple[float, float, float]] = None
    my_vel: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    my_omega: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    my_is_air: bool = False
    my_state: int = 0
    my_is_dead: bool = False
    my_name: str = ""
    my_name_key: str = ""
    my_box_data: Any = None
    my_barrel_data: Any = None
    my_dynamic_geometry: Any = None
    my_rot: Any = None

    # Ballistic profile
    ballistic_profile: Dict = field(default_factory=get_unarmed_ballistic_profile)
    current_zeroing: float = 0.0

    # All valid enemy targets (pre-filtered, pre-fetched)
    valid_targets: List[TargetSnapshot] = field(default_factory=list)
    # Dead enemy unit samples used to recognize a same-player duplicate at its wreck.
    dead_unit_observations: List[UnitIdentityObservation] = field(default_factory=list)

    # Active missiles pre-scanned in background thread (0ms overhead in paintGL!)
    missiles: List[Any] = field(default_factory=list)
    missile_terminal_entities: Dict[int, Dict[str, Any]] = field(default_factory=dict)
    missile_candidate_seen_ptrs: List[int] = field(default_factory=list)
    missile_scan_seq: int = 0
    missile_scan_t: float = 0.0
    missile_scan_duration_ms: float = 0.0
    missile_read_stats: Dict[str, int] = field(default_factory=dict)
    ecs_full_sweep_active: bool = False
    ecs_full_sweep_cursor: int = 0
    ecs_select_state: str = ""
    ecs_working: bool = False

    # SAM Flight-Recorder status
    sam_log_seq: int = 0
    sam_log_last_reason: str = ""
    sam_log_last_path: str = ""
    sam_log_total_dumps: int = 0
    sam_log_ring_len: int = 0

    # Active target selection
    active_target_ptr: int = 0

    # Unit list metadata
    all_unit_ptrs: set = field(default_factory=set)
    unit_name_by_id: Dict[int, str] = field(default_factory=dict)
    unit_ptr_by_id: Dict[int, int] = field(default_factory=dict)
    unit_name_by_ptr: Dict[int, str] = field(default_factory=dict)
    unit_team_by_ptr: Dict[int, int] = field(default_factory=dict)
    unit_is_air_by_ptr: Dict[int, bool] = field(default_factory=dict)

    # Worker performance
    worker_fps: float = 0.0
    worker_dt: float = 0.0


# ---------------------------------------------------------------------------
# Worker Thread
# ---------------------------------------------------------------------------
class DataPumpWorker(QThread):
    """
    Background thread that continuously reads game memory and produces
    FrameSnapshot objects for the GUI thread to render.
    """

    # Signal emitted when a new snapshot is ready
    new_frame = pyqtSignal(object)  # FrameSnapshot

    def __init__(
        self,
        scanner: MemoryScanner,
        base_address: int,
        target_fps: float = 80.0,
        # Pass references to overlay helper functions that are defined
        # in radar_overlay.py (to avoid circular imports)
        read_ballistic_profile_fn=None,
        reset_ballistic_fn=None,
        get_dynamic_target_box_data_fn=None,
        get_dynamic_my_geometry_fn=None,
        stabilize_velocity_fn=None,
        resolve_is_air_fn=None,
        resolve_unit_family_fn=None,
        is_boat_like_fn=None,
        is_recon_drone_fn=None,
        is_fixed_recon_ghost_fn=None,
        is_recon_alert_ready_fn=None,
        is_air_unit_in_watch_fn=None,
        filter_constants=None,
    ):
        super().__init__()
        self.scanner = scanner
        self.base_address = base_address
        self.target_fps = target_fps
        self._stop_flag = False

        # External function references (injected from radar_overlay)
        self._read_ballistic_profile = read_ballistic_profile_fn
        self._reset_ballistic = reset_ballistic_fn
        self._get_dynamic_target_box_data = get_dynamic_target_box_data_fn
        self._get_dynamic_my_geometry = get_dynamic_my_geometry_fn
        self._stabilize_velocity = stabilize_velocity_fn
        self._resolve_is_air = resolve_is_air_fn
        self._resolve_unit_family = resolve_unit_family_fn
        self._is_boat_like = is_boat_like_fn
        self._is_recon_drone = is_recon_drone_fn
        self._is_fixed_recon_ghost = is_fixed_recon_ghost_fn
        self._is_recon_alert_ready = is_recon_alert_ready_fn
        self._is_air_unit_in_watch = is_air_unit_in_watch_fn
        self._filter_constants = filter_constants or {}

        # ----- Worker-owned caches -----
        self.profile_cache: Dict[int, dict] = {}
        self.unit_id_cache: Dict[int, Tuple[int, str, float]] = {}  # u_ptr -> (unit_id, name, last_seen)
        self.player_identity_cache: Dict[int, dict] = {}  # unit_id -> recently observed PlayerInfo identity
        self.active_targets: Dict[int, dict] = {}  # u_ptr -> {"snapshot": t_snap, "last_seen": now}
        self.air_spawn_watch = AirUnitWatchTracker()

        self.last_my_unit: int = 0
        self.last_my_team: int = 0
        self.last_cgame_base: int = 0
        self.my_unit_spawn_grace_until: float = 0.0

        # Worker FPS tracking
        self._last_frame_time = time.time()
        self._worker_fps = 0.0

        # Background missile scanner (removes all missile scan overhead from paintGL)
        self.missile_scanner = MissileScanner()
        self.latest_missiles: List[Any] = []
        self.latest_missile_terminal_entities: Dict[int, Dict[str, Any]] = {}
        self.last_missile_scan_t: float = 0.0
        self.last_missile_scan_attempt_t: float = 0.0
        self.last_missile_scan_duration_ms: float = 0.0
        self.missile_scan_interval: float = 0.08
        self.missile_scan_seq: int = 0

        # Asynchronous SAM Flight-Recorder (0ms GUI impact)
        self.sam_logger = FlightTraceLogger() if ENABLE_SAM_FLIGHT_LOGGING else None
        self._sam_overlay_lock = threading.Lock()
        self._latest_overlay_decisions: List[Dict[str, Any]] = []
        self._pending_sam_triggers: List[Tuple[str, Dict[str, Any], bool]] = []
        self._pending_manual_trace_flushes: List[Tuple[float, str, Dict[str, Any], bool]] = []
        self._was_my_air_alive: bool = False
        self._last_alive_air_ctx: Dict[str, Any] = {}
        self._sam_aim_streak_start: float = 0.0

        # Thread-safe snapshot buffer
        self._latest_snapshot = FrameSnapshot()
        self._snapshot_lock = threading.Lock()

    def submit_overlay_decisions(self, decisions: List[Dict[str, Any]]) -> None:
        """Called by GUI thread to attach overlay threat decisions into ring buffer."""
        if self.sam_logger is None:
            return
        with self._sam_overlay_lock:
            self._latest_overlay_decisions = list(decisions or [])

    def request_manual_sam_dump(self, reason: str = "manual_f7", meta: Optional[Dict[str, Any]] = None) -> None:
        """Called by GUI thread (F7 hotkey) to trigger an async deep raw + ring flush."""
        if self.sam_logger is None:
            return
        queued_meta = dict(meta or {})
        queued_meta["trace_requested_at"] = time.time()
        with self._sam_overlay_lock:
            if len(self._pending_sam_triggers) < 8:
                self._pending_sam_triggers.append((reason, queued_meta, True))

    def report_unalerted_threat(self, info: Dict[str, Any]) -> None:
        """Called by GUI thread when a fast closing enemy missile had threat_to_me == False."""
        if self.sam_logger is None:
            return
        with self._sam_overlay_lock:
            if len(self._pending_sam_triggers) < 8:
                self._pending_sam_triggers.append(("unalerted_close_missile", dict(info or {}), False))

    @staticmethod
    def _collect_near_sam_units(valid_targets: List[TargetSnapshot], my_pos: Optional[Tuple[float, float, float]]) -> List[Dict[str, Any]]:
        if not my_pos:
            return []
        sam_units = []
        for t_snap in valid_targets:
            if t_snap.is_air or t_snap.dist > 18000.0:
                continue
            name_s = (t_snap.short_name or t_snap.raw_name or "").lower()
            sub_s = (t_snap.subclass or "").lower()
            is_spaa_or_sam = ("spaa" in sub_s) or any(h in name_s for h in _SAM_UNIT_NAME_HINTS)
            if not is_spaa_or_sam:
                continue
            aim_deg = None
            is_aiming = False
            if t_snap.barrel_data:
                b_base, b_tip = t_snap.barrel_data
                bx, by, bz = b_tip[0] - b_base[0], b_tip[1] - b_base[1], b_tip[2] - b_base[2]
                tx, ty, tz = my_pos[0] - b_base[0], my_pos[1] - b_base[1], my_pos[2] - b_base[2]
                b_len = math.sqrt(bx * bx + by * by + bz * bz)
                t_len = math.sqrt(tx * tx + ty * ty + tz * tz)
                if b_len > 0.001 and t_len > 0.001:
                    cos_v = max(-1.0, min(1.0, (bx * tx + by * ty + bz * tz) / (b_len * t_len)))
                    aim_deg = round(math.degrees(math.acos(cos_v)), 2)
                    is_aiming = aim_deg <= 15.0
            sam_units.append({
                "ptr": hex(t_snap.u_ptr),
                "name": t_snap.short_name or t_snap.raw_name,
                "dist": round(float(t_snap.dist), 1),
                "aim_angle_deg": aim_deg,
                "is_aiming_me": is_aiming,
            })
        return sam_units

    def _flush_sam_log(self, reason: str, meta: Optional[Dict[str, Any]] = None, capture_deep: bool = True, force: bool = False) -> bool:
        if self.sam_logger is None or not self.sam_logger.can_flush(reason, force=force):
            return False
        deep_raw = None
        raw_trace = None
        if capture_deep and self.scanner and self.base_address:
            try:
                deep_raw = self.missile_scanner.capture_deep_raw_snapshot(self.scanner, self.base_address)
            except Exception:
                deep_raw = None
        if reason == "manual_f7":
            try:
                raw_trace = self.missile_scanner.get_raw_trace_snapshot(
                    seconds=F7_RAW_TRACE_PRE_ROLL_S + F7_RAW_TRACE_POST_ROLL_S
                )
            except Exception:
                raw_trace = []
            meta = dict(meta or {})
            meta["raw_trace_pre_roll_s"] = F7_RAW_TRACE_PRE_ROLL_S
            meta["raw_trace_post_roll_s"] = F7_RAW_TRACE_POST_ROLL_S
        return self.sam_logger.request_flush(
            reason, meta=meta, deep_raw=deep_raw, raw_trace=raw_trace, force=force
        )

    @staticmethod
    def _serialize_accepted_missile(m: Any) -> Dict[str, Any]:
        return {
            "ptr": hex(m.ptr),
            "name": m.name,
            "profile": getattr(m, "profile", ""),
            "pos": [round(float(x), 2) for x in m.pos],
            "vel": [round(float(x), 2) for x in m.vel],
            "speed": round(float(m.speed), 2),
            "phase": int(getattr(m, "phase", 0)),
            "detonated_flag_raw": int(getattr(m, "detonated_flag_raw", 0)),
            "state": int(getattr(m, "state", 0)),
            "eid": int(getattr(m, "entity_id", 0)),
            "owner": hex(m.owner) if getattr(m, "owner", 0) else "0x0",
            "guid": hex(m.guidance_ptr) if getattr(m, "guidance_ptr", 0) else "0x0",
            "is_locked": bool(getattr(m, "is_locked", False)),
            "is_tracking": bool(getattr(m, "is_tracking", False)),
            "tracking": int(getattr(m, "tracking", 0)),
            "target_id": int(getattr(m, "target_id", 0)),
            "entry_idx": int(getattr(m, "entry_idx", -1)),
            "source": str(getattr(m, "source", "") or ""),
        }

    def _apply_sam_logger_status(self, snap: FrameSnapshot) -> None:
        if self.sam_logger is not None:
            st = self.sam_logger.get_status()
            snap.sam_log_seq = st["seq"]
            snap.sam_log_last_reason = st["last_reason"]
            snap.sam_log_last_path = st["last_path"]
            snap.sam_log_total_dumps = st["total_dumps"]
            snap.sam_log_ring_len = st["ring_len"]

    def get_latest_snapshot(self) -> FrameSnapshot:
        with self._snapshot_lock:
            return self._latest_snapshot

    def clear_missile_cache(self):
        """Reset missile scanner cache and clear latest missile list"""
        if hasattr(self, 'missile_scanner') and self.missile_scanner:
            self.missile_scanner.clear_cache()
        self.latest_missiles.clear()
        self.latest_missile_terminal_entities.clear()
        self.missile_scan_seq = 0
        self.last_missile_scan_t = 0.0
        self.last_missile_scan_attempt_t = 0.0

    def request_stop(self):
        self._stop_flag = True

    def run(self):
        """Main worker loop — runs on background QThread."""
        sleep_s = 1.0 / max(self.target_fps, 1.0)

        while not self._stop_flag:
            try:
                snapshot = self._gather_frame()
                with self._snapshot_lock:
                    self._latest_snapshot = snapshot
                self.new_frame.emit(snapshot)
            except Exception as e:
                dprint(f"DataPumpWorker error: {e}", force=True)
                empty_snap = FrameSnapshot(
                    timestamp=time.time(),
                    is_valid=False,
                )
                with self._snapshot_lock:
                    self._latest_snapshot = empty_snap
                self.new_frame.emit(empty_snap)

            # Adaptive sleep to hit target FPS
            elapsed = time.time() - self._last_frame_time
            remaining = sleep_s - elapsed
            if remaining > 0.001:
                time.sleep(remaining)

        if self.sam_logger is not None:
            self.sam_logger.close()
        dprint("DataPumpWorker stopped.", force=True)

    def stop(self):
        """Signals the worker thread to stop and waits for it to finish."""
        self._stop_flag = True
        self.wait(1000)
        if self.sam_logger is not None:
            self.sam_logger.close()

    # ------------------------------------------------------------------
    # Core data gathering (was previously inside paintGL L3150-L3650)
    # ------------------------------------------------------------------
    def _gather_frame(self) -> FrameSnapshot:
        now = time.time()
        dt = now - self._last_frame_time
        self._last_frame_time = now
        if dt > 0:
            self._worker_fps = (self._worker_fps * 0.9) + ((1.0 / dt) * 0.1)

        snap = FrameSnapshot(
            timestamp=now,
            worker_fps=self._worker_fps,
            worker_dt=dt,
        )

        if not self.scanner.is_alive():
            return snap

        # --- 1. CGame Base ---
        cgame_base = get_cgame_base_fast(self.scanner, self.base_address, hint_cgame=self.last_cgame_base)
        if cgame_base == 0:
            self.profile_cache.clear()
            self.player_identity_cache.clear()
            self.active_targets.clear()
            self.air_spawn_watch.clear()
            self.last_cgame_base = 0
            self.last_my_unit = 0
            mul.reset_runtime_caches(clear_view=True, scanner=self.scanner)
            if self._reset_ballistic:
                self._reset_ballistic()
            snap.ballistic_profile = get_unarmed_ballistic_profile()
            snap.is_valid = False
            return snap

        if cgame_base != self.last_cgame_base:
            self.last_cgame_base = cgame_base
            self.profile_cache.clear()
            self.player_identity_cache.clear()
            self.active_targets.clear()
            self.air_spawn_watch.clear()
            mul.reset_runtime_caches(clear_view=False, scanner=self.scanner)
            if self._reset_ballistic:
                self._reset_ballistic()
        snap.cgame_base = cgame_base

        # --- 2. View Matrix ---
        try:
            view_matrix = get_view_matrix(self.scanner, cgame_base)
            snap.view_matrix = view_matrix
        except Exception:
            pass

        # --- 3. All Units ---
        all_units_data = get_all_units(self.scanner, cgame_base)
        snap.all_unit_ptrs = {u_ptr for u_ptr, _ in all_units_data}

        # --- 4. My Unit ---
        my_unit, my_team = get_local_team(self.scanner, self.base_address)
        if my_team:
            self.last_my_team = my_team
        effective_my_team = my_team or self.last_my_team
        snap.my_unit = my_unit
        snap.my_unit_id = get_unit_id(self.scanner, my_unit) if my_unit else -1
        snap.my_team = effective_my_team

        my_pos = get_unit_pos(self.scanner, my_unit) if my_unit else None
        snap.my_pos = my_pos

        my_state = 0
        if my_unit:
            st_raw = self.scanner.read_mem(my_unit + OFF_UNIT_STATE, 2)
            if st_raw and len(st_raw) == 2:
                my_state = struct.unpack("<H", st_raw)[0]
        snap.my_state = my_state
        snap.my_is_dead = bool(my_state >= 2)

        # 🛡️ Match / Vehicle Gate: หากไม่มีตัวรถของตนเอง หรือไม่มีเป้าหมายในฉาก หรือตัวเราตายแล้ว (Dead/Spectator)
        # ให้ล้างแคชเป้าหมายและขีปนาวุธทิ้งทันที และไม่ส่งเป้าหมายหลอกที่ค้างอยู่เด็ดขาด
        if (not my_unit) or (not my_pos) or (len(all_units_data) == 0) or snap.my_is_dead:
            if snap.my_is_dead and self._was_my_air_alive:
                death_meta = dict(self._last_alive_air_ctx)
                death_meta["my_state"] = my_state
                self._flush_sam_log("player_died", meta=death_meta, capture_deep=True, force=True)
            self._was_my_air_alive = False
            self._sam_aim_streak_start = 0.0
            self.profile_cache.clear()
            self.unit_id_cache.clear()
            self.player_identity_cache.clear()
            self.active_targets.clear()
            self.air_spawn_watch.clear()
            self.clear_missile_cache()
            self.last_my_unit = 0
            if self._reset_ballistic:
                self._reset_ballistic()
            snap.all_unit_ptrs = set()
            snap.valid_targets = []
            snap.missiles = []
            snap.ballistic_profile = get_unarmed_ballistic_profile()
            self._apply_sam_logger_status(snap)
            snap.is_valid = False
            return snap

        # Cache reset on my_unit change
        if my_unit and self.last_my_unit and my_unit != self.last_my_unit:
            self.profile_cache.clear()
            self.unit_id_cache.clear()
            self.player_identity_cache.clear()
            self.active_targets.clear()
            self.air_spawn_watch.clear()
            self.clear_missile_cache()
            if self._reset_ballistic:
                self._reset_ballistic()
            self.last_my_unit = my_unit
            self.my_unit_spawn_grace_until = now + 0.40
        elif my_unit and not self.last_my_unit:
            self.last_my_unit = my_unit

        # --- 5. Ballistic Profile ---
        if self._read_ballistic_profile and my_unit:
            snap.ballistic_profile = self._read_ballistic_profile(
                self.scanner, cgame_base, my_unit=my_unit
            )
        else:
            if self._reset_ballistic:
                self._reset_ballistic()
            snap.ballistic_profile = get_unarmed_ballistic_profile()
        snap.current_zeroing = get_sight_compensation_factor(
            self.scanner, self.base_address
        )

        # Determine my_is_air
        my_is_air = False
        for u_ptr, is_air in all_units_data:
            if u_ptr == my_unit:
                my_is_air = is_air
                break
        if my_unit:
            my_profile = get_unit_filter_profile(self.scanner, my_unit)
            snap.my_name = my_profile.get("short_name") or ""
            snap.my_name_key = my_profile.get("unit_key") or ""
            if my_profile.get("kind") == "air":
                my_is_air = True
            elif my_profile.get("kind") == "ground":
                my_is_air = False
        snap.my_is_air = my_is_air

        # Build a compact all-unit trace only on missile-log ticks. Positions
        # are then sampled at the same cadence as the F7 timeline, not every GUI frame.
        trace_units_this_tick = (
            self.sam_logger is not None
            and (now - self.last_missile_scan_attempt_t) >= self.missile_scan_interval
        )
        unit_trace: List[Dict[str, Any]] = []
        if trace_units_this_tick and my_unit:
            unit_trace.append({
                "unit_id": int(snap.my_unit_id) if snap.my_unit_id > 0 else None,
                "ptr": hex(my_unit),
                "name": snap.my_name or "YOU",
                "team": int(effective_my_team or 0),
                "is_air": bool(my_is_air),
                "state": int(my_state) if st_raw and len(st_raw) == 2 else None,
                "is_dead": bool(snap.my_is_dead) if st_raw and len(st_raw) == 2 else None,
                "pos": [round(float(v), 2) for v in my_pos] if my_pos else None,
                "dist_m": 0.0 if my_pos else None,
                "state_read_ok": bool(st_raw and len(st_raw) == 2),
                "is_real_player": True,
            })

        # My velocity:
        # AIR uses get_my_air_velocity (double precision 24 bytes).
        # GROUND my_vel is owned and stabilized exclusively by GUI thread at steady 60Hz to prevent cache collisions and jitter!
        my_spawn_in_grace = now < self.my_unit_spawn_grace_until
        if my_spawn_in_grace:
            snap.my_vel = (0.0, 0.0, 0.0)
            snap.my_omega = (0.0, 0.0, 0.0)
        elif my_unit:
            if my_is_air:
                snap.my_vel = get_my_air_velocity(self.scanner, my_unit) or (0.0, 0.0, 0.0)
                snap.my_omega = get_my_air_omega(self.scanner, my_unit) or (0.0, 0.0, 0.0)
            else:
                snap.my_vel = None
                snap.my_omega = (0.0, 0.0, 0.0)

        # My box data & barrel (heavy reads)
        if my_unit and my_pos and not my_is_air:
            try:
                snap.my_box_data = get_unit_3d_box_data(self.scanner, my_unit, False)
                if snap.my_box_data:
                    snap.my_barrel_data = get_weapon_barrel(
                        self.scanner, my_unit,
                        snap.my_box_data[0], snap.my_box_data[3],
                        should_log=False,
                    )
                    if self._get_dynamic_my_geometry:
                        snap.my_dynamic_geometry = self._get_dynamic_my_geometry(
                            self.scanner, cgame_base, my_unit, snap.my_box_data,
                        )
            except Exception:
                pass

        snap.my_rot = get_unit_rotation(self.scanner, my_unit) if my_unit else None

        # --- 6. Valid Targets ---
        fc = self._filter_constants
        NON_PLAYABLE_HINTS = fc.get("NON_PLAYABLE_RUNTIME_HINTS", ())
        MAX_GROUND_DIST = fc.get("MAX_GROUND_TARGET_DISTANCE", 20000.0)
        MAX_AIR_DIST = fc.get("MAX_AIR_TARGET_DISTANCE", 28000.0)
        ORIGIN_GHOST_RADIUS = fc.get("ORIGIN_GHOST_RADIUS", 35.0)
        ORIGIN_GHOST_MY_MIN = fc.get("ORIGIN_GHOST_MY_DIST_MIN", 250.0)
        IGNORE_ALL_BOATS = fc.get("IGNORE_ALL_BOATS", False)
        NAME_PREFIXES = fc.get("NAME_PREFIXES", [])
        SHOW_BOT_UNITS = fc.get("SHOW_BOT_UNITS", True)

        valid_targets = []
        current_seen_ptrs = set()

        for u_ptr, is_air in all_units_data:
            if u_ptr == my_unit:
                continue
            current_seen_ptrs.add(u_ptr)

            # Check cached profile to determine if name is already resolved
            cached_prof = self.profile_cache.get(u_ptr)
            cached_name = cached_prof.get("resolved_name") if cached_prof else None
            need_read_name = not (cached_name and cached_name.lower() not in ("none", "unknown", "c", ""))

            # 🚀 Fast single-chunk status read: 0x0CB0 to 0x1030 (covers timer, invul, state, player_info, team, info_ptr)
            start_off = min(0x0CB0, mul.OFF_INVUL_TIMER, mul.OFF_INVULNERABLE) if (mul.OFF_INVUL_TIMER and mul.OFF_INVULNERABLE) else 0x0CB0
            max_end = max(
                (mul.OFF_UNIT_INFO + 8) if mul.OFF_UNIT_INFO else 0x1020,
                (mul.OFF_UNIT_TEAM + 1) if mul.OFF_UNIT_TEAM else 0x1009,
                start_off + 0x380
            )
            buf_len = max_end - start_off
            status_chunk = self.scanner.read_mem(u_ptr + start_off, buf_len)
            p_info = 0
            status_chunk_ok = bool(status_chunk and len(status_chunk) >= buf_len)
            state_read_ok = status_chunk_ok
            if status_chunk_ok:
                invul_timer_raw = struct.unpack_from("<f", status_chunk, mul.OFF_INVUL_TIMER - start_off)[0] if mul.OFF_INVUL_TIMER else -1.0
                invul_byte = status_chunk[mul.OFF_INVULNERABLE - start_off] if mul.OFF_INVULNERABLE else 0
                u_state = struct.unpack_from("<H", status_chunk, mul.OFF_UNIT_STATE - start_off)[0] if mul.OFF_UNIT_STATE else 0
                p_info = struct.unpack_from("<Q", status_chunk, mul.OFF_PLAYER_INFO - start_off)[0] if mul.OFF_PLAYER_INFO else 0
                u_team = status_chunk[mul.OFF_UNIT_TEAM - start_off] if (mul.OFF_UNIT_TEAM and (mul.OFF_UNIT_TEAM - start_off) < len(status_chunk)) else 0
                info_ptr_now = struct.unpack_from("<Q", status_chunk, mul.OFF_UNIT_INFO - start_off)[0] if (mul.OFF_UNIT_INFO and (mul.OFF_UNIT_INFO - start_off + 8) <= len(status_chunk)) else 0

                is_invul = bool(invul_byte != 0 or invul_timer_raw > 0.05)
                invul_timer = max(0.0, float(invul_timer_raw))
                is_real_player = is_valid_ptr(p_info)
            else:
                is_invul, invul_timer = get_unit_invulnerable(self.scanner, u_ptr)
                is_real_player = get_unit_is_real_player(self.scanner, u_ptr)
                info_ptr_raw = self.scanner.read_mem(u_ptr + mul.OFF_UNIT_INFO, 8) if mul.OFF_UNIT_INFO else None
                info_ptr_now = struct.unpack("<Q", info_ptr_raw)[0] if (info_ptr_raw and len(info_ptr_raw) == 8) else 0
                player_info_raw = self.scanner.read_mem(u_ptr + OFF_PLAYER_INFO, 8) if OFF_PLAYER_INFO else None
                p_info = struct.unpack("<Q", player_info_raw)[0] if (player_info_raw and len(player_info_raw) == 8) else 0
                status_raw = get_unit_status(self.scanner, u_ptr, read_name=False)
                state_read_ok = bool(status_raw)
                u_team, u_state, _, _ = status_raw if status_raw else (0, 0, "", 0)
            is_enemy_team = u_team != 0 and (effective_my_team == 0 or u_team != effective_my_team)
            player_id = read_player_identity_value(self.scanner, p_info) if is_enemy_team else None

            # Pre-cache unit metadata (name, team, info_ptr) for ALL units (both friendlies and enemies) for missile tracking
            cached_id_entry = self.unit_id_cache.get(u_ptr)
            needs_name_refresh = False
            if not cached_id_entry:
                needs_name_refresh = True
            elif isinstance(cached_id_entry, dict):
                # Detect recycled pointer or respawned entity
                if cached_id_entry.get("info_ptr") != info_ptr_now or (now - cached_id_entry.get("last_check", 0.0)) > 4.0:
                    needs_name_refresh = True
            else:
                needs_name_refresh = True

            if needs_name_refresh:
                try:
                    uid = get_unit_id(self.scanner, u_ptr)
                    if uid > 0:
                        prof = get_unit_filter_profile(self.scanner, u_ptr)
                        dna = get_unit_detailed_dna(self.scanner, u_ptr) or {}
                        uname = dna.get("short_name") or prof.get("short_name") or prof.get("display_name") or f"Unit #{uid}"
                        is_u_air = (prof.get("kind") == "air") or bool(is_air)
                        self.unit_id_cache[u_ptr] = {
                            "uid": uid,
                            "name": uname,
                            "team": u_team,
                            "info_ptr": info_ptr_now,
                            "is_air": is_u_air,
                            "last_seen": now,
                            "last_check": now,
                        }
                except Exception:
                    pass
            elif isinstance(cached_id_entry, dict):
                cached_id_entry["last_seen"] = now
                cached_id_entry["team"] = u_team

            cached_id_entry = self.unit_id_cache.get(u_ptr)
            try:
                observed_unit_id = int(
                    cached_id_entry.get("uid", -1)
                    if isinstance(cached_id_entry, dict)
                    else cached_id_entry[0]
                    if isinstance(cached_id_entry, (tuple, list)) and cached_id_entry
                    else -1
                )
            except (TypeError, ValueError, OverflowError):
                observed_unit_id = -1
            if observed_unit_id <= 0:
                try:
                    observed_unit_id = int(get_unit_id(self.scanner, u_ptr))
                except Exception:
                    observed_unit_id = -1

            cached_player_identity = self.player_identity_cache.get(observed_unit_id)
            if observed_unit_id > 0 and player_id is not None:
                self.player_identity_cache[observed_unit_id] = {
                    "player_id": int(player_id),
                    "player_info_ptr": int(p_info or 0),
                    "last_seen": now,
                }
            elif (
                observed_unit_id > 0
                and p_info
                and cached_player_identity
                and cached_player_identity.get("player_info_ptr") != p_info
                and u_state < 2
            ):
                # A live unit now points at a different PlayerInfo object; do
                # not carry the previous owner's cached identity across reuse.
                self.player_identity_cache.pop(observed_unit_id, None)
                cached_player_identity = None
            elif (
                u_state >= 2
                and cached_player_identity
                and now - cached_player_identity.get("last_seen", 0.0) <= 30.0
                and (not p_info or cached_player_identity.get("player_info_ptr") == p_info)
            ):
                # The game can clear PlayerInfo from a wreck after death. Use
                # only the identity recorded for this exact session unit ID.
                player_id = cached_player_identity.get("player_id")

            trace_pos = get_unit_pos(self.scanner, u_ptr) if trace_units_this_tick else None
            trace_record = None
            if trace_units_this_tick:
                cached_unit_name = ""
                cached_unit_is_air = bool(is_air)
                if isinstance(cached_id_entry, dict):
                    cached_unit_name = cached_id_entry.get("name") or ""
                    cached_unit_is_air = bool(cached_id_entry.get("is_air", is_air))
                elif isinstance(cached_id_entry, (tuple, list)) and len(cached_id_entry) > 1:
                    cached_unit_name = str(cached_id_entry[1] or "")
                if not cached_unit_name and observed_unit_id > 0:
                    cached_unit_name = f"Unit #{observed_unit_id}"
                trace_record = {
                    "unit_id": int(observed_unit_id) if observed_unit_id > 0 else None,
                    "ptr": hex(u_ptr),
                    "name": str(cached_unit_name),
                    "team": int(u_team),
                    "is_air": cached_unit_is_air,
                    "state": int(u_state) if state_read_ok else None,
                    "is_dead": bool(u_state >= 2) if state_read_ok else None,
                    "pos": [round(float(v), 2) for v in trace_pos] if trace_pos else None,
                    "dist_m": round(math.dist(trace_pos, my_pos), 1) if trace_pos and my_pos else None,
                    "state_read_ok": bool(state_read_ok),
                    "is_real_player": bool(is_real_player),
                    "player_identity": int(player_id) if player_id is not None else None,
                }
                unit_trace.append(trace_record)

            # 💀 Dead wreckage filter (state >= 2 means burnt-out wreck; state == 1 is burning/critical)
            if u_state >= 2:
                self.active_targets.pop(u_ptr, None)
                if is_enemy_team:
                    try:
                        dead_prof = cached_prof
                        if not dead_prof or dead_prof.get("info_ptr") != info_ptr_now:
                            profile = get_unit_filter_profile(self.scanner, u_ptr)
                            dna = get_unit_detailed_dna(self.scanner, u_ptr) or {}
                            unit_id = get_unit_id(self.scanner, u_ptr)
                            dead_prof = {
                                "profile": profile,
                                "dna": dna,
                                "info_ptr": info_ptr_now,
                                "unit_id": unit_id,
                                "last_seen": now,
                            }
                            if is_valid_ptr(info_ptr_now):
                                self.profile_cache[u_ptr] = dead_prof
                        else:
                            profile = dead_prof.get("profile") or {}
                            dna = dead_prof.get("dna") or {}
                            unit_id = dead_prof.get("unit_id", -1)

                        if observed_unit_id > 0:
                            unit_id = observed_unit_id
                        try:
                            unit_id = int(unit_id or 0)
                        except (TypeError, ValueError, OverflowError):
                            unit_id = 0
                        if unit_id <= 0:
                            unit_id = get_unit_id(self.scanner, u_ptr)

                        profile = dead_prof.get("profile") or {}
                        dna = dead_prof.get("dna") or {}
                        profile_tag = (profile.get("tag") or "").lower()
                        profile_path = (profile.get("path") or "").lower()
                        if (
                            unit_id <= 0
                            or profile.get("skip")
                            or profile_tag in ("exp_aaa", "exp_fortification", "exp_structure", "exp_zero")
                            or "air_defence/" in profile_path
                            or "structures/" in profile_path
                            or "dummy_plane" in profile_path
                        ):
                            continue

                        dead_type_key = (
                            profile.get("unit_key")
                            or dna.get("name_key")
                            or profile.get("path")
                            or ""
                        )
                        dead_pos = trace_pos or get_unit_pos(self.scanner, u_ptr)
                        if dead_type_key and dead_pos:
                            if trace_record is not None:
                                trace_record["pos"] = [round(float(v), 2) for v in dead_pos]
                                trace_record["dist_m"] = round(math.dist(dead_pos, my_pos), 1) if my_pos else None
                                trace_record["type_key"] = str(dead_type_key)
                            snap.dead_unit_observations.append(UnitIdentityObservation(
                                unit_id=int(unit_id),
                                player_id=player_id,
                                team=int(u_team),
                                pos=tuple(float(v) for v in dead_pos),
                                type_key=str(dead_type_key),
                            ))
                    except Exception:
                        pass
                continue

            # Team filter
            if u_team == 0 or (effective_my_team != 0 and u_team == effective_my_team):
                continue

            # Read name & reload only when needed
            if need_read_name:
                st = get_unit_status(self.scanner, u_ptr, read_name=True)
                unit_name = st[2] if st else "UNKNOWN"
                reload_val = st[3] if st else -1
            else:
                unit_name = cached_name or "UNKNOWN"
                reload_raw = self.scanner.read_mem(u_ptr + mul.OFF_UNIT_RELOAD, 1) if mul.OFF_UNIT_RELOAD else None
                reload_val = reload_raw[0] if reload_raw else -1

            # Cache immutable Profile & DNA to eliminate 6+ syscalls per unit
            if cached_prof and (cached_prof.get("info_ptr") == info_ptr_now or not is_valid_ptr(info_ptr_now)):
                profile = cached_prof["profile"]
                dna = cached_prof["dna"]
                cached_prof["last_seen"] = now
            else:
                profile = get_unit_filter_profile(self.scanner, u_ptr)
                dna = get_unit_detailed_dna(self.scanner, u_ptr) or {}
                unit_id = get_unit_id(self.scanner, u_ptr)
                if is_valid_ptr(info_ptr_now):
                    self.profile_cache[u_ptr] = {
                        "profile": profile,
                        "dna": dna,
                        "info_ptr": info_ptr_now,
                        "last_seen": now,
                        "unit_id": unit_id,
                    }
                    cached_prof = self.profile_cache[u_ptr]

            # Profile-based filtering
            if profile.get("skip"):
                continue
            profile_tag = (profile.get("tag") or "").lower()
            profile_path = (profile.get("path") or "").lower()
            if profile_tag in ("exp_aaa", "exp_fortification", "exp_structure", "exp_zero"):
                continue
            if ("air_defence/" in profile_path) or ("structures/" in profile_path) or ("dummy_plane" in profile_path):
                continue

            short_name = (dna.get("short_name") or "").strip()
            subclass = (dna.get("subclass") or profile.get("subclass") or "").strip()
            family_name = (dna.get("family") or "").strip()
            name_key = (dna.get("name_key") or "").strip()
            profile_unit_key = profile.get("unit_key") or ""

            # Resolve is_air
            resolved_is_air = is_air
            if self._resolve_is_air:
                resolved_is_air = self._resolve_is_air(
                    is_air, family_name, profile_tag, profile_path,
                )

            # Resolve name with sticky caching (never degrades into UNKNOWN or another name)
            cached_name = cached_prof.get("resolved_name") if cached_prof else None
            if cached_name and cached_name.lower() not in ("none", "unknown", "c", ""):
                resolved_name = cached_name
            else:
                resolved_name = short_name
                if (not resolved_name) or (resolved_name.lower() in ("none", "unknown", "c")):
                    resolved_name = unit_name
                if (not resolved_name) or (len(resolved_name) < 2) or (resolved_name.lower() in ("unknown", "c", "none")):
                    resolved_name = profile.get("display_name") or "unknown"
                if resolved_name and resolved_name.lower() not in ("none", "unknown", "c", "") and cached_prof:
                    cached_prof["resolved_name"] = resolved_name

            # Runtime filter
            runtime_filter_blob = " ".join((
                (resolved_name or ""),
                short_name, family_name, name_key,
                (profile.get("display_name") or ""),
                profile_unit_key, profile_path, profile_tag,
            )).lower()
            if any(h in runtime_filter_blob for h in NON_PLAYABLE_HINTS):
                continue

            # Boat filter
            if self._is_boat_like and self._is_boat_like(
                family_name, profile_tag, profile_path,
                profile_unit_key, name_key, short_name,
            ):
                if IGNORE_ALL_BOATS or (not my_is_air):
                    continue

            is_recon_drone = False
            if self._is_recon_drone:
                is_recon_drone = self._is_recon_drone(runtime_filter_blob)

            # 🤖 Bot filter (Toggle via SHOW_BOT_UNITS) - Recon drones bypass bot filter even when uncontrolled
            if not SHOW_BOT_UNITS and not is_real_player and not is_recon_drone:
                continue

            # Position
            pos = trace_pos or get_unit_pos(self.scanner, u_ptr)
            if not pos or all(abs(v) < 0.1 for v in pos):
                continue

            # Recon ghost drone filter (synced with radar_overlay)
            if is_recon_drone and self._is_fixed_recon_ghost and self._is_fixed_recon_ghost(u_ptr, pos, now):
                continue

            # ✈️ Air spawn watch filter (ghost air units with AirVEL != 0, frozen POS & invul)
            if resolved_is_air:
                air_vel = get_air_velocity(self.scanner, u_ptr)
                is_watch = False
                if self._is_air_unit_in_watch:
                    is_watch = self._is_air_unit_in_watch(u_ptr, resolved_is_air, pos, air_vel, invul_timer, now)
                elif hasattr(self, 'air_spawn_watch'):
                    is_watch = self.air_spawn_watch.is_in_watch(u_ptr, resolved_is_air, pos, air_vel, invul_timer, now)
                if is_watch:
                    self.active_targets.pop(u_ptr, None)
                    continue

            # Origin ghost
            pos_origin_dist = math.sqrt(pos[0] ** 2 + pos[1] ** 2 + pos[2] ** 2)
            if pos_origin_dist <= ORIGIN_GHOST_RADIUS:
                if my_pos and math.sqrt(my_pos[0] ** 2 + my_pos[1] ** 2 + my_pos[2] ** 2) >= ORIGIN_GHOST_MY_MIN:
                    continue

            # Distance
            dist_to_me = 0.0
            if my_pos:
                dx = pos[0] - my_pos[0]
                dy = pos[1] - my_pos[1]
                dz = pos[2] - my_pos[2]
                dist_to_me = math.sqrt(dx * dx + dy * dy + dz * dz)
                if dist_to_me > (MAX_AIR_DIST if resolved_is_air else MAX_GROUND_DIST):
                    continue

            # Ground and Air velocity stabilization is owned 100% by GUI thread at 60Hz
            pre_vel = None

            # Pre-resolve unit family (cached permanently per unit)
            unit_family = cached_prof.get("unit_family") if cached_prof else None
            if unit_family is None and self._resolve_unit_family:
                try:
                    unit_family = self._resolve_unit_family(
                        family_name,
                        profile_tag,
                        profile_path,
                        profile_unit_key,
                        name_key,
                        short_name,
                        resolved_is_air,
                        self.scanner,
                        u_ptr,
                        subclass=subclass,
                    )
                    if unit_family is None:
                        unit_family = 0
                    if cached_prof:
                        cached_prof["unit_family"] = unit_family
                except Exception:
                    unit_family = 0
                    if cached_prof:
                        cached_prof["unit_family"] = 0

            # ===== PRE-FETCH HEAVY DATA (bbox, barrel) =====
            t_snap = TargetSnapshot(
                u_ptr=u_ptr,
                raw_name=resolved_name,
                short_name=short_name,
                subclass=subclass,
                family_name=family_name,
                name_key=name_key,
                profile_tag=profile_tag,
                profile_path=profile_path,
                profile_unit_key=profile_unit_key,
                reload_val=reload_val,
                is_air=resolved_is_air,
                pos=pos,
                dist=dist_to_me,
                vel=pre_vel,
                is_recon_drone=is_recon_drone,
                unit_family=unit_family,
                is_invul=is_invul,
                invul_timer=invul_timer,
                is_real_player=is_real_player,
                unit_id=observed_unit_id,
                player_id=player_id,
                team=int(u_team),
                state=int(u_state),
            )

            if trace_record is not None:
                trace_record["pos"] = [round(float(v), 2) for v in t_snap.pos] if t_snap.pos else None
                trace_record["dist_m"] = round(float(t_snap.dist), 1)
                trace_record["name"] = t_snap.short_name or t_snap.raw_name or trace_record["name"]
                trace_record["type_key"] = t_snap.name_key or t_snap.profile_unit_key or t_snap.profile_path

            # Pre-fetch box data (heavy memory read optimized with bbox cache)
            try:
                cached_bbox = cached_prof.get("bbox") if cached_prof else None
                if cached_bbox:
                    bmin, bmax, dyn_src = cached_bbox
                    live_box_pos, rot = get_unit_pos_and_rot(self.scanner, u_ptr)
                    box_pos = live_box_pos or pos
                    t_snap.pos = box_pos
                    t_snap.box_data = (box_pos, bmin, bmax, rot) if rot else None
                    t_snap.dynamic_box_source = dyn_src
                    t_snap.bmin = bmin
                    t_snap.bmax = bmax
                    t_snap.rot = rot
                else:
                    if self._get_dynamic_target_box_data:
                        box_result = self._get_dynamic_target_box_data(
                            self.scanner, u_ptr, resolved_is_air,
                        )
                        if box_result:
                            t_snap.box_data = box_result[0]
                            t_snap.dynamic_box_source = box_result[1] if len(box_result) > 1 else ""
                    else:
                        t_snap.box_data = get_unit_3d_box_data(
                            self.scanner, u_ptr, resolved_is_air,
                        )

                    # Extract pos, bmin, bmax, rot directly from box_data without redundant syscalls!
                    if t_snap.box_data:
                        t_snap.pos = t_snap.box_data[0] or t_snap.pos
                        t_snap.bmin = t_snap.box_data[1]
                        t_snap.bmax = t_snap.box_data[2]
                        t_snap.rot = t_snap.box_data[3]
                        if cached_prof and t_snap.bmin and t_snap.bmax:
                            cached_prof["bbox"] = (t_snap.bmin, t_snap.bmax, t_snap.dynamic_box_source)
                    else:
                        t_snap.bmin, t_snap.bmax = get_unit_bbox(self.scanner, u_ptr)
                        t_snap.rot = get_unit_rotation(self.scanner, u_ptr)
                        if cached_prof and t_snap.bmin and t_snap.bmax:
                            cached_prof["bbox"] = (t_snap.bmin, t_snap.bmax, "")
            except Exception:
                pass

            # Pre-fetch barrel data for all valid ground targets (no distance cap so long-range SPAA reactions work smoothly off-thread)
            rot_for_barrel = t_snap.rot or (t_snap.box_data[3] if t_snap.box_data and len(t_snap.box_data) > 3 else None)
            if rot_for_barrel and (not resolved_is_air):
                try:
                    t_snap.barrel_data = get_weapon_barrel(
                        self.scanner, u_ptr,
                        t_snap.pos, rot_for_barrel,
                        should_log=False,
                        info_ptr=info_ptr_now,
                    )
                except Exception:
                    pass

            valid_targets.append(t_snap)

        for unit_id, cached_identity in list(self.player_identity_cache.items()):
            if now - cached_identity.get("last_seen", 0.0) > 30.0:
                del self.player_identity_cache[unit_id]

        # Anti-blink tracking: preserve targets across momentary frame dropouts (80ms grace)
        now_valid_ptrs = {t.u_ptr for t in valid_targets}
        for t in valid_targets:
            self.active_targets[t.u_ptr] = {"snapshot": t, "last_seen": now}

        if now_valid_ptrs:
            for u_ptr, trk in list(self.active_targets.items()):
                if u_ptr not in now_valid_ptrs:
                    # 80ms grace (approx 4-6 frames) to bridge temporary memory read collision,
                    # but only if the unit still exists in the game unit list (not despawned)
                    if u_ptr in current_seen_ptrs and (now - trk["last_seen"]) <= 0.08:
                        valid_targets.append(trk["snapshot"])
                    else:
                        del self.active_targets[u_ptr]
        else:
            self.active_targets.clear()

        # Clean profile cache (5-second grace period)
        for ptr in list(self.profile_cache.keys()):
            if ptr not in current_seen_ptrs:
                last_seen = self.profile_cache[ptr].get("last_seen", 0.0)
                if (now - last_seen) > 5.0:
                    del self.profile_cache[ptr]

        if hasattr(self, 'air_spawn_watch'):
            self.air_spawn_watch.cleanup(now)

        # Clean unit_id cache (10-second grace period for despawned units)
        for ptr, item in list(self.unit_id_cache.items()):
            if ptr not in current_seen_ptrs:
                last_seen_val = item.get("last_seen", 0.0) if isinstance(item, dict) else item[2]
                if (now - last_seen_val) > 10.0:
                    del self.unit_id_cache[ptr]

        # Clean bone_cache in scanner for despawned units (Thread-safe)
        if hasattr(self.scanner, "bone_cache") and self.scanner.bone_cache:
            active_ptrs = set(current_seen_ptrs)
            if snap.my_unit:
                active_ptrs.add(snap.my_unit)
            cleanup_weapon_barrel_cache(self.scanner, active_ptrs)

        # Track alive air state for player_died trigger
        if snap.my_is_air and not snap.my_is_dead:
            self._was_my_air_alive = True
            self._last_alive_air_ctx = {
                "aircraft_name": snap.my_name,
                "my_unit": hex(my_unit) if my_unit else "0x0",
                "my_is_air": True,
                "my_pos": [round(float(x), 2) for x in my_pos] if my_pos else None,
            }
        else:
            self._was_my_air_alive = False

        # Scan for missiles periodically in background thread (0ms in paintGL)
        if (now - self.last_missile_scan_attempt_t) >= self.missile_scan_interval:
            scan_wall_started = time.time()
            self.last_missile_scan_attempt_t = scan_wall_started
            reject_log: List[Dict[str, Any]] = []
            scan_started = time.perf_counter()
            m_res = None
            try:
                m_res = self.missile_scanner.scan(self.scanner, self.base_address, reject_log=reject_log)
                if m_res is not None:
                    self.latest_missiles = m_res
                    self.latest_missile_terminal_entities = dict(
                        getattr(self.missile_scanner, "last_terminal_entities", {}) or {}
                    )
                    self.missile_scan_seq += 1
            except Exception:
                m_res = None
            finally:
                self.last_missile_scan_duration_ms = (time.perf_counter() - scan_started) * 1000.0
                if m_res is not None:
                    # Timestamp the middle of the actual missile scan, not the worker-cycle start.
                    self.last_missile_scan_t = scan_wall_started + (
                        self.last_missile_scan_duration_ms / 2000.0
                    )

            if self.sam_logger is not None:
                with self._sam_overlay_lock:
                    overlay_decisions = list(self._latest_overlay_decisions)
                    pending_triggers = list(self._pending_sam_triggers)
                    self._pending_sam_triggers.clear()

                near_sam_units = self._collect_near_sam_units(valid_targets, my_pos) if snap.my_is_air else []
                self.sam_logger.record_tick({
                    "t": now,
                    "my_name": snap.my_name,
                    "my_unit": hex(my_unit) if my_unit else "0x0",
                    "my_unit_id": snap.my_unit_id,
                    "my_is_air": snap.my_is_air,
                    "my_is_dead": snap.my_is_dead,
                    "my_pos": [round(float(x), 2) for x in my_pos] if my_pos else None,
                    "my_vel": [round(float(x), 2) for x in snap.my_vel] if snap.my_vel else None,
                    "ecs_state": getattr(self.missile_scanner, "ecs_state", ""),
                    "proj_cnt": getattr(self.missile_scanner, "_last_proj_cnt", 0),
                    "proj_cap": getattr(self.missile_scanner, "_last_proj_cap", 0),
                    "missile_scan_seq": self.missile_scan_seq,
                    "missile_scan_t": self.last_missile_scan_t,
                    "missile_terminal_entities": dict(
                        getattr(self.missile_scanner, "last_terminal_entities", {}) or {}
                    ),
                    "missile_read_stats": dict(getattr(self.missile_scanner, "last_scan_read_stats", {}) or {}),
                    "missile_candidate_seen_ptrs": [
                        hex(ptr) for ptr in sorted(
                            getattr(self.missile_scanner, "last_raw_trace_candidates_seen", set()) or set()
                        )
                    ],
                    "accepted_missiles": [self._serialize_accepted_missile(m) for m in (self.latest_missiles or [])],
                    "rejected_candidates": reject_log[:40],
                    "near_sam_units": near_sam_units,
                    "unit_trace": unit_trace,
                    "overlay_decisions": overlay_decisions,
                })

                base_meta = {"aircraft_name": snap.my_name, "my_is_air": snap.my_is_air}
                # Pending GUI triggers (F7 manual mark or unalerted close missile)
                for trig_reason, trig_meta, trig_force in pending_triggers:
                    merged = dict(base_meta, **trig_meta)
                    if trig_reason == "manual_f7":
                        # Keep collecting the post-trigger portion before snapshotting
                        # the raw struct ring and flight timeline.
                        self._pending_manual_trace_flushes.append((
                            time.monotonic() + F7_RAW_TRACE_POST_ROLL_S,
                            trig_reason,
                            merged,
                            trig_force,
                        ))
                    else:
                        self._flush_sam_log(trig_reason, meta=merged, capture_deep=True, force=trig_force)

                if self._pending_manual_trace_flushes:
                    now_mono = time.monotonic()
                    still_pending = []
                    for deadline, trig_reason, merged, trig_force in self._pending_manual_trace_flushes:
                        if now_mono >= deadline:
                            self._flush_sam_log(
                                trig_reason, meta=merged, capture_deep=True, force=trig_force
                            )
                        else:
                            still_pending.append((deadline, trig_reason, merged, trig_force))
                    self._pending_manual_trace_flushes = still_pending

                # Auto-trigger: non-trivial rejected projectile candidate while flying
                if snap.my_is_air and reject_log:
                    interesting = [r for r in reject_log if r.get("reason") in _NON_TRIVIAL_REJECT_REASONS]
                    if interesting:
                        self._flush_sam_log(
                            "rejected_candidate",
                            meta=dict(base_meta, first_reject=interesting[0].get("reason"), count=len(interesting)),
                            capture_deep=True,
                            force=False,
                        )

                # Auto-trigger: enemy SAM/SPAA aiming directly at player continuously for >= 1.2s with 0 missiles detected
                any_aiming = any(su.get("is_aiming_me") for su in near_sam_units)
                if snap.my_is_air and any_aiming and not (self.latest_missiles or []):
                    if self._sam_aim_streak_start <= 0.0:
                        self._sam_aim_streak_start = now
                    elif (now - self._sam_aim_streak_start) >= 1.2:
                        aiming_names = [su.get("name") for su in near_sam_units if su.get("is_aiming_me")]
                        self._flush_sam_log(
                            "sam_aiming_no_missile",
                            meta=dict(base_meta, aiming_units=aiming_names),
                            capture_deep=True,
                            force=False,
                        )
                        self._sam_aim_streak_start = now
                else:
                    self._sam_aim_streak_start = 0.0

        # Build unit_id mapping and unit_ptr mapping (All units: YOU, friendlies, enemies)
        unit_name_by_id = {}
        unit_ptr_by_id = {}
        unit_name_by_ptr = {}
        unit_team_by_ptr = {}
        unit_is_air_by_ptr = {}

        if snap.my_unit:
            unit_name_by_ptr[snap.my_unit] = snap.my_name or "YOU"
            unit_team_by_ptr[snap.my_unit] = snap.my_team
            unit_is_air_by_ptr[snap.my_unit] = snap.my_is_air
            if snap.my_unit_id > 0:
                unit_name_by_id[snap.my_unit_id] = snap.my_name or "YOU"
                unit_ptr_by_id[snap.my_unit_id] = snap.my_unit

        for u_ptr, entry in self.unit_id_cache.items():
            if isinstance(entry, dict):
                uid = entry.get("uid", -1)
                uname = entry.get("name", "")
                uteam = entry.get("team", 0)
                uair = entry.get("is_air", False)
            else:
                uid, uname, _ = entry
                uteam = 0
                uair = False

            if uname:
                unit_name_by_ptr[u_ptr] = uname
                unit_team_by_ptr[u_ptr] = uteam
                unit_is_air_by_ptr[u_ptr] = uair
            if uid > 0:
                unit_name_by_id[uid] = uname
                unit_ptr_by_id[uid] = u_ptr

        for t_snap in valid_targets:
            t_name = t_snap.short_name or t_snap.raw_name
            if t_name:
                unit_name_by_ptr[t_snap.u_ptr] = t_name
                unit_team_by_ptr[t_snap.u_ptr] = getattr(t_snap, 'team', 0)
                unit_is_air_by_ptr[t_snap.u_ptr] = t_snap.is_air
            c_prof = self.profile_cache.get(t_snap.u_ptr)
            if c_prof:
                uid = c_prof.get("unit_id")
                if uid is None and self.scanner:
                    uid = get_unit_id(self.scanner, t_snap.u_ptr)
                    c_prof["unit_id"] = uid
                if uid and uid > 0:
                    unit_name_by_id[uid] = t_name
                    unit_ptr_by_id[uid] = t_snap.u_ptr

        snap.unit_name_by_id = unit_name_by_id
        snap.unit_ptr_by_id = unit_ptr_by_id
        snap.unit_name_by_ptr = unit_name_by_ptr
        snap.unit_team_by_ptr = unit_team_by_ptr
        snap.unit_is_air_by_ptr = unit_is_air_by_ptr

        snap.missiles = list(self.latest_missiles)
        snap.missile_terminal_entities = dict(self.latest_missile_terminal_entities)
        snap.missile_candidate_seen_ptrs = sorted(
            getattr(self.missile_scanner, "last_raw_trace_candidates_seen", set()) or set()
        )
        snap.missile_scan_seq = self.missile_scan_seq
        snap.missile_scan_t = self.last_missile_scan_t
        snap.missile_scan_duration_ms = self.last_missile_scan_duration_ms
        snap.missile_read_stats = dict(getattr(self.missile_scanner, "last_scan_read_stats", {}) or {})
        snap.ecs_full_sweep_active = bool(getattr(self.missile_scanner, "_full_sweep_active", False))
        snap.ecs_full_sweep_cursor = int(getattr(self.missile_scanner, "_full_sweep_cursor", 0) or 0)
        snap.ecs_select_state = getattr(self.missile_scanner, 'ecs_state', "")
        snap.ecs_working = getattr(self.missile_scanner, 'ecs_working', False)
        snap.valid_targets = valid_targets
        self._apply_sam_logger_status(snap)
        snap.is_valid = True
        return snap

"""Auto Countermeasure stage policy and wave state."""

from dataclasses import dataclass


# Shared keyboard and system settings.
ENABLE_AUTO_COUNTERMEASURE = True
AUTO_CM_KEY = "num+"
AUTO_CM_HOLD_MS = 55
AUTO_CM_WAVE_FIRE_GAP_MS = 125

# หยุดยิง CM ซ้ำให้ missile ลูกเดิม หลังยืนยันว่ามันผ่านจุดเข้าใกล้เรามากที่สุดแล้ว
# ใช้ตำแหน่งสัมพัทธ์ที่อ่านได้ใหม่หลายครั้ง เพื่อแยกการผ่านเป้าออกจากข้อมูลค้างหรือ jitter
AUTO_CM_PASS_BY_ENABLED = True  # เปิด/ปิดการระงับหลังผ่านเป้าและการ re-arm ของ missile ลูกเดิม
AUTO_CM_PASS_BY_CONFIRM_SCANS = 2  # จำนวนตัวอย่างตำแหน่งใหม่ติดกันที่ต้องผ่านเกณฑ์ จึงยืนยันว่าพ้นจุดใกล้สุด
AUTO_CM_PASS_BY_MIN_OPENING_SPEED_MPS = 25.0  # ต้องกำลังถอยห่างจากเราในแนวรัศมีอย่างน้อยค่านี้ (ม./วินาที)
AUTO_CM_PASS_BY_MIN_RANGE_GROWTH_M = 25.0  # ระยะล่าสุดต้องเพิ่มจากระยะต่ำสุดในตัวอย่างก่อนหน้าอย่างน้อยค่านี้ (เมตร)
AUTO_CM_PASS_BY_REARM_CONFIRM_SCANS = 2  # หลังถูกระงับ ต้องผ่านเกณฑ์กลับมาเป็นภัยติดกันกี่ตัวอย่างจึง re-arm
AUTO_CM_PASS_BY_REARM_MIN_CLOSING_SPEED_MPS = 10.0  # re-arm เมื่อกลับเข้าหาเราในแนวรัศมีอย่างน้อยค่านี้ (ม./วินาที)
AUTO_CM_PASS_BY_REARM_CPA_MAX_MISS_M = 150.0  # re-arm เฉพาะเมื่อจุดผ่านที่คาดการณ์อยู่ห่างเราไม่เกินค่านี้ (เมตร)
AUTO_CM_PASS_BY_REARM_HORIZON_S = 4.0  # จุดเข้าใกล้สุดที่คาดการณ์ต้องอยู่ภายในเวลานี้ (วินาที) จึงนับเป็นการกลับมาหาเรา

# Stage 1: early warning / long range.
AUTO_CM_STAGE1_ENABLED = True
AUTO_CM_STAGE1_MAX_RANGE = 4000.0
AUTO_CM_STAGE1_TIME_LEFT = 6.0
# Wait this long after a missile first qualifies for Stage 1 before reacting.
AUTO_CM_STAGE1_FIRST_SEEN_DELAY_S = 1.2
AUTO_CM_STAGE1_COUNTDOWN = 0.333
AUTO_CM_STAGE1_WAVE_ENABLED = True
AUTO_CM_STAGE1_WAVE_FIRE_AMOUNT = 1
AUTO_CM_STAGE1_WAVE_CHECK_DELAY_S = 1.1
AUTO_CM_STAGE1_WAVE_RETRY_DELAY_S = 0.88

# Stage 2: close range / panic.
AUTO_CM_STAGE2_ENABLED = True
AUTO_CM_STAGE2_MAX_RANGE = 2400.0
AUTO_CM_STAGE2_TIME_LEFT = 3.7
# Shorter confirmation delay because this stage is more urgent.
AUTO_CM_STAGE2_FIRST_SEEN_DELAY_S = 1.0
AUTO_CM_STAGE2_COUNTDOWN = 0.222
AUTO_CM_STAGE2_WAVE_ENABLED = True
AUTO_CM_STAGE2_WAVE_FIRE_AMOUNT = 2
AUTO_CM_STAGE2_WAVE_CHECK_DELAY_S = 0.55
AUTO_CM_STAGE2_WAVE_RETRY_DELAY_S = 0.44

# Stage 3: last chance.
AUTO_CM_STAGE3_ENABLED = True
AUTO_CM_STAGE3_MAX_RANGE = 1000.0
AUTO_CM_STAGE3_TIME_LEFT = 1.7
# Keep the last-chance stage responsive while avoiding a same-frame reaction.
AUTO_CM_STAGE3_FIRST_SEEN_DELAY_S = 0.10
AUTO_CM_STAGE3_COUNTDOWN = 0.25
AUTO_CM_STAGE3_WAVE_ENABLED = False
AUTO_CM_STAGE3_WAVE_FIRE_AMOUNT = 1
AUTO_CM_STAGE3_WAVE_CHECK_DELAY_S = 0.20
AUTO_CM_STAGE3_WAVE_RETRY_DELAY_S = 0.30

AUTO_CM_STAGE_CONFIG = {
    1: {
        "enabled": AUTO_CM_STAGE1_ENABLED,
        "max_range": AUTO_CM_STAGE1_MAX_RANGE,
        "time_left": AUTO_CM_STAGE1_TIME_LEFT,
        "first_seen_delay": AUTO_CM_STAGE1_FIRST_SEEN_DELAY_S,
        "countdown": AUTO_CM_STAGE1_COUNTDOWN,
        "wave_enabled": AUTO_CM_STAGE1_WAVE_ENABLED,
        "wave_fire_amount": AUTO_CM_STAGE1_WAVE_FIRE_AMOUNT,
        "wave_check_delay": AUTO_CM_STAGE1_WAVE_CHECK_DELAY_S,
        "wave_retry_delay": AUTO_CM_STAGE1_WAVE_RETRY_DELAY_S,
    },
    2: {
        "enabled": AUTO_CM_STAGE2_ENABLED,
        "max_range": AUTO_CM_STAGE2_MAX_RANGE,
        "time_left": AUTO_CM_STAGE2_TIME_LEFT,
        "first_seen_delay": AUTO_CM_STAGE2_FIRST_SEEN_DELAY_S,
        "countdown": AUTO_CM_STAGE2_COUNTDOWN,
        "wave_enabled": AUTO_CM_STAGE2_WAVE_ENABLED,
        "wave_fire_amount": AUTO_CM_STAGE2_WAVE_FIRE_AMOUNT,
        "wave_check_delay": AUTO_CM_STAGE2_WAVE_CHECK_DELAY_S,
        "wave_retry_delay": AUTO_CM_STAGE2_WAVE_RETRY_DELAY_S,
    },
    3: {
        "enabled": AUTO_CM_STAGE3_ENABLED,
        "max_range": AUTO_CM_STAGE3_MAX_RANGE,
        "time_left": AUTO_CM_STAGE3_TIME_LEFT,
        "first_seen_delay": AUTO_CM_STAGE3_FIRST_SEEN_DELAY_S,
        "countdown": AUTO_CM_STAGE3_COUNTDOWN,
        "wave_enabled": AUTO_CM_STAGE3_WAVE_ENABLED,
        "wave_fire_amount": AUTO_CM_STAGE3_WAVE_FIRE_AMOUNT,
        "wave_check_delay": AUTO_CM_STAGE3_WAVE_CHECK_DELAY_S,
        "wave_retry_delay": AUTO_CM_STAGE3_WAVE_RETRY_DELAY_S,
    },
}


@dataclass(frozen=True)
class AutoCMThreat:
    missile: object
    distance: float
    time_to_impact: float
    guided: bool
    exact_locked: bool
    targeted_other: bool = False
    no_target_id: bool = False
    cpa_confirmed: bool = False
    passed_by: bool = False


def _auto_cm_missile_key(missile):
    """Identify one live missile; entity_id also guards against pointer reuse."""
    return (
        int(getattr(missile, "ptr", 0) or 0),
        int(getattr(missile, "entity_id", 0) or 0),
    )


class AutoCMController:
    """Stage and wave policy, independent of rendering and keyboard I/O."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.last_trigger_t = 0.0
        self.active_stage = 0
        self.next_trigger_t = 0.0
        self.trigger_count = 0
        self.wave_next_check_t = 0.0
        self.wave_target_ids = set()
        self.first_seen_by_missile = {}

    def clear_active(self, now, clear_first_seen=True):
        if self.active_stage != 0:
            self.active_stage = 0
            self.trigger_count = 0
            self.next_trigger_t = max(self.next_trigger_t, now)
        self.wave_next_check_t = 0.0
        self.wave_target_ids.clear()
        if clear_first_seen:
            self.first_seen_by_missile.clear()

    def update(self, threats, now, enabled, fire_countermeasure, watched_missiles=None):
        """Update policy and ask the caller to fire when a CM action is due.

        `fire_countermeasure(amount)` owns keyboard scheduling and returns whether
        the requested volley was accepted. `watched_missiles` keeps first-seen
        timestamps alive while a missile is temporarily untracked or diverted.
        """
        watched_keys = (
            {_auto_cm_missile_key(missile) for missile in watched_missiles}
            if watched_missiles is not None
            else None
        )
        stage_target_ids = {1: set(), 2: set(), 3: set()}
        candidate_stage_delays = {1: {}, 2: {}, 3: {}}

        if enabled:
            for threat in threats:
                missile = threat.missile
                if getattr(missile, "tracking", 0) == 0:
                    continue
                if threat.passed_by:
                    continue
                if threat.targeted_other:
                    continue
                if threat.no_target_id and not threat.cpa_confirmed:
                    continue
                if not (threat.guided or threat.exact_locked):
                    continue

                missile_key = _auto_cm_missile_key(missile)
                for stage in (3, 2, 1):
                    config = AUTO_CM_STAGE_CONFIG[stage]
                    if not config["enabled"]:
                        continue
                    if (
                        threat.distance <= config["max_range"]
                        or threat.time_to_impact <= config["time_left"]
                    ):
                        # If TTI qualifies a stage before the missile enters that
                        # stage's distance range, use the conservative Stage 1
                        # first-seen delay instead of the shorter close-range delay.
                        delay_config = config
                        if threat.distance > config["max_range"]:
                            delay_config = AUTO_CM_STAGE_CONFIG[1]
                        candidate_stage_delays[stage][missile_key] = max(
                            0.0,
                            float(delay_config["first_seen_delay"]),
                        )

        current_candidates = set()
        for stage, missile_delays in candidate_stage_delays.items():
            for missile_key, first_seen_delay in missile_delays.items():
                current_candidates.add(missile_key)
                first_seen_t = self.first_seen_by_missile.setdefault(missile_key, now)
                if now - first_seen_t >= first_seen_delay:
                    stage_target_ids[stage].add(missile_key)

        # Retain first-seen time while the missile's ECS track still exists; this
        # lets a reacquired missile resume immediately instead of restarting delay.
        retained_keys = watched_keys if watched_keys is not None else current_candidates
        self.first_seen_by_missile = {
            key: seen_t
            for key, seen_t in self.first_seen_by_missile.items()
            if key in retained_keys
        }

        highest_stage = max(
            (stage for stage, missile_keys in stage_target_ids.items() if missile_keys),
            default=0,
        )

        if highest_stage == 0:
            # Stop the active wave when no threat qualifies, but preserve first-seen
            # timers for missiles that remain in the live watch list.
            has_watched_tracks = bool(watched_keys) if watched_keys is not None else bool(current_candidates)
            self.clear_active(now, clear_first_seen=not has_watched_tracks)
            return self.active_stage

        config = AUTO_CM_STAGE_CONFIG[highest_stage]
        countdown = config["countdown"]
        fire_amount = max(1, int(config["wave_fire_amount"]))
        fire_gap_ms = max(0, int(AUTO_CM_WAVE_FIRE_GAP_MS))
        volley_duration = (
            fire_amount * max(0, AUTO_CM_HOLD_MS)
            + max(0, fire_amount - 1) * fire_gap_ms
        ) / 1000.0
        time_since_last = now - self.last_trigger_t
        should_trigger = False
        follow_delay = 0.0

        if config["wave_enabled"]:
            check_due = self.wave_next_check_t > 0.0
            if not check_due:
                should_trigger = (
                    now >= self.next_trigger_t
                    and time_since_last >= countdown
                )
                follow_delay = config["wave_check_delay"]
            elif now >= self.wave_next_check_t:
                still_tracking = any(
                    _auto_cm_missile_key(threat.missile) in self.wave_target_ids
                    and getattr(threat.missile, "tracking", 0) != 0
                    and not threat.passed_by
                    and not threat.targeted_other
                    and (not threat.no_target_id or threat.cpa_confirmed)
                    and (threat.guided or threat.exact_locked)
                    for threat in threats
                )
                if still_tracking:
                    should_trigger = True
                    follow_delay = config["wave_retry_delay"]
                else:
                    self.wave_next_check_t = 0.0
                    self.wave_target_ids.clear()

            self.active_stage = highest_stage
            if should_trigger and fire_countermeasure(fire_amount):
                if not check_due:
                    self.wave_target_ids = set(stage_target_ids[highest_stage])
                self.last_trigger_t = now
                self.wave_next_check_t = (
                    now + volley_duration + follow_delay
                    + (0.05 if fire_amount > 1 else 0.0)
                )
                self.next_trigger_t = self.wave_next_check_t
                self.trigger_count += fire_amount
        else:
            self.wave_next_check_t = 0.0
            self.wave_target_ids.clear()
            if now >= self.next_trigger_t and time_since_last >= countdown:
                should_trigger = True
            elif highest_stage >= 2 and self.active_stage != highest_stage:
                if time_since_last >= countdown:
                    should_trigger = True

            self.active_stage = highest_stage
            if should_trigger and fire_countermeasure(1):
                self.last_trigger_t = now
                self.next_trigger_t = now + countdown
                self.trigger_count += 1

        return self.active_stage

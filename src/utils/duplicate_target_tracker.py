"""Suppress stationary duplicate target markers around recently dead units."""

import math
from dataclasses import dataclass
from typing import Dict, Optional, Set, Tuple

import src.utils.mul as mul
from src.utils.mul import is_valid_ptr


# Live transition dump: PlayerInfo+0xB0 is a stable 32-bit per-player value
# adjacent to the inline player name at +0xB8. It remained unchanged across
# M42 unit 2235's alive-to-dead transition and differed on another player.
# Treat it as a runtime identity key; ref5's LocalPlayer.MemberId at +0x278 is
# not the PlayerInfo field and this candidate is not labeled MemberId.
PLAYER_INFO_IDENTITY_VALUE_OFFSET = 0x00B0
_IDENTITY_VALUE_MAX = 0x7FFFFFFFFFFFFFFF


@dataclass(frozen=True)
class UnitIdentityObservation:
    """The minimum data needed to compare a live unit with a dead unit."""

    unit_id: int
    player_id: Optional[int]
    team: int
    pos: Tuple[float, float, float]
    type_key: str


def read_player_identity_value(scanner, player_info_ptr: int) -> Optional[int]:
    """Read the candidate 32-bit PlayerInfo identity field from configured offset."""

    if not is_valid_ptr(player_info_ptr):
        return None
    try:
        offset = int(getattr(mul, "OFF_PLAYER_INFO_IDENTITY_CANDIDATE", PLAYER_INFO_IDENTITY_VALUE_OFFSET))
        raw = scanner.read_mem(int(player_info_ptr) + offset, 4)
    except Exception:
        raw = None
    if not raw or len(raw) != 4:
        return None

    identity_value = int.from_bytes(raw, "little", signed=False)
    if identity_value == 0 or identity_value == 0xFFFFFFFF or identity_value > 0x7FFFFFFF:
        return None
    return identity_value


class DuplicateTargetTracker:
    """Tracks death positions and hides stationary same-player duplicates."""

    WAIT_SECONDS = 5.0
    DEAD_POSITION_RADIUS = 0.50
    MOVEMENT_TOLERANCE = 0.25
    DEATH_HISTORY_SECONDS = 30.0
    PENDING_IDLE_SECONDS = 10.0
    IDENTITY_VALUE_STABILITY_SECONDS = 0.20

    def __init__(self):
        self._identity_value_samples: Dict[int, dict] = {}
        self._dead_units: Dict[tuple, dict] = {}
        self._pending: Dict[tuple, dict] = {}

    def reset(self) -> None:
        self._identity_value_samples.clear()
        self._dead_units.clear()
        self._pending.clear()

    def _identity_value_is_stable(self, value, frame_token: int, now: float) -> bool:
        try:
            identity_value = int(value)
        except (TypeError, ValueError, OverflowError):
            return False
        if identity_value <= 0 or identity_value > _IDENTITY_VALUE_MAX:
            return False

        sample = self._identity_value_samples.get(identity_value)
        if not sample or now - sample["last_seen"] > 2.0:
            self._identity_value_samples[identity_value] = {
                "first_seen": now,
                "last_seen": now,
                "last_frame": frame_token,
                "sightings": 1,
            }
            return False

        if sample["last_frame"] != frame_token:
            sample["sightings"] += 1
            sample["last_frame"] = frame_token
        sample["last_seen"] = now
        return (
            sample["sightings"] >= 2
            and now - sample["first_seen"] >= self.IDENTITY_VALUE_STABILITY_SECONDS
        )

    @staticmethod
    def _distance(a, b) -> float:
        dx = float(a[0]) - float(b[0])
        dy = float(a[1]) - float(b[1])
        dz = float(a[2]) - float(b[2])
        return math.sqrt(dx * dx + dy * dy + dz * dz)

    @staticmethod
    def _identity_key(observation: UnitIdentityObservation) -> tuple:
        return (
            int(observation.player_id),
            int(observation.team),
            str(observation.type_key).strip().lower(),
        )

    def filter_targets(
        self,
        targets,
        dead_observations,
        frame_token: int,
        now: float,
    ) -> Set[int]:
        """Return stationary duplicates to hide; unknown IDs use spatial evidence."""
        for observation in dead_observations or ():
            if not isinstance(observation, UnitIdentityObservation):
                continue
            if observation.unit_id <= 0 or not observation.type_key:
                continue

            identity_is_stable = self._identity_value_is_stable(
                observation.player_id, frame_token, now
            )
            identity = self._identity_key(observation) if identity_is_stable else None
            type_key = str(observation.type_key).strip().lower()
            unit_id = int(observation.unit_id)

            # Keep a previously verified owner record when the game clears
            # PlayerInfo from the same corpse on later frames.
            existing_known = next((
                dead for dead in self._dead_units.values()
                if dead.get("unit_id") == unit_id
                and dead.get("team") == int(observation.team)
                and dead.get("type_key") == type_key
                and dead.get("identity") is not None
            ), None)
            if identity is None and existing_known is not None:
                existing_known["last_seen"] = now
                continue

            if identity is not None:
                for old_key, old_dead in list(self._dead_units.items()):
                    if (
                        old_dead.get("unit_id") == unit_id
                        and old_dead.get("team") == int(observation.team)
                        and old_dead.get("type_key") == type_key
                        and old_dead.get("identity") is None
                    ):
                        del self._dead_units[old_key]

            key = (identity, int(observation.team), type_key, unit_id)
            dead = self._dead_units.get(key)
            if dead is None:
                dead = {
                    "identity": identity,
                    "player_id": int(observation.player_id) if identity is not None else None,
                    "team": int(observation.team),
                    "type_key": type_key,
                    "unit_id": unit_id,
                    "pos": observation.pos,
                }
                self._dead_units[key] = dead
            dead["last_seen"] = now

        normalized_targets = []
        for observation in targets or ():
            if not isinstance(observation, UnitIdentityObservation):
                continue
            if observation.unit_id <= 0 or not observation.type_key:
                continue
            identity_is_stable = self._identity_value_is_stable(
                observation.player_id, frame_token, now
            )
            normalized_targets.append((
                observation,
                int(observation.player_id) if identity_is_stable else None,
            ))

        for key, dead in list(self._dead_units.items()):
            if now - dead.get("last_seen", now) > self.DEATH_HISTORY_SECONDS:
                del self._dead_units[key]

        seen_candidates = set()
        suppressed = set()
        for observation, player_id in normalized_targets:
            type_key = str(observation.type_key).strip().lower()
            identity = (
                (int(player_id), int(observation.team), type_key)
                if player_id is not None
                else None
            )
            candidate_key = (
                identity,
                int(observation.team),
                type_key,
                int(observation.unit_id),
            )
            seen_candidates.add(candidate_key)

            # Compare explicit owner IDs when both sides have them. If the
            # corpse lost PlayerInfo before this process started, use type,
            # team, position, and the 5-second movement check as fallback.
            matching_deaths = [
                dead for dead in self._dead_units.values()
                if dead["team"] == int(observation.team)
                and dead["type_key"] == type_key
                and dead["unit_id"] != int(observation.unit_id)
                and self._distance(observation.pos, dead["pos"]) <= self.DEAD_POSITION_RADIUS
                and not (
                    player_id is not None
                    and dead.get("player_id") is not None
                    and int(player_id) != int(dead["player_id"])
                )
            ]
            closest_dead = min(
                matching_deaths,
                key=lambda dead: self._distance(observation.pos, dead["pos"]),
                default=None,
            )

            pending = self._pending.get(candidate_key)
            if closest_dead is None and pending is None:
                continue

            if pending is None:
                pending = {
                    "first_seen": now,
                    "last_seen": now,
                    "initial_pos": observation.pos,
                    "dead_pos": closest_dead["pos"],
                    "confirmed_duplicate": False,
                }
                self._pending[candidate_key] = pending
            else:
                pending["last_seen"] = now

            movement = self._distance(observation.pos, pending["initial_pos"])
            remains_at_death_position = self._distance(observation.pos, pending["dead_pos"]) <= self.DEAD_POSITION_RADIUS
            if movement > self.MOVEMENT_TOLERANCE or not remains_at_death_position:
                del self._pending[candidate_key]
                continue

            if now - pending["first_seen"] >= self.WAIT_SECONDS:
                pending["confirmed_duplicate"] = True
            suppressed.add(int(observation.unit_id))

        for key, pending in list(self._pending.items()):
            if key not in seen_candidates and now - pending.get("last_seen", now) > self.PENDING_IDLE_SECONDS:
                del self._pending[key]

        for identity_value, sample in list(self._identity_value_samples.items()):
            if now - sample.get("last_seen", now) > 30.0:
                del self._identity_value_samples[identity_value]

        return suppressed

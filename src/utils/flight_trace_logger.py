"""Async flight trace logger for diagnosing missile detection and overlay behavior."""

from collections import deque
from datetime import datetime
import json
import os
import queue
import shutil
import threading
import time
from typing import Any, Dict, List, Optional


_DEFAULT_LOG_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "logs", "flight_traces")
)


def _safe_chmod_tree(root_dir: str) -> None:
    """Relax permissions so files written under sudo remain readable by regular users."""
    try:
        os.chmod(root_dir, 0o777)
        for cur_root, dirs, files in os.walk(root_dir):
            for d in dirs:
                os.chmod(os.path.join(cur_root, d), 0o777)
            for f in files:
                os.chmod(os.path.join(cur_root, f), 0o666)
    except Exception:
        pass


def _json_default(obj: Any) -> Any:
    if isinstance(obj, set):
        return sorted(obj)
    if isinstance(obj, bytes):
        return obj.hex()
    return str(obj)


class FlightTraceLogger:
    """Thread-safe 15-second ring buffer + async writer for undetected SAM diagnostics."""

    def __init__(
        self,
        output_dir: str = _DEFAULT_LOG_ROOT,
        buffer_seconds: float = 15.0,
        maxlen: int = 120,
        max_events: int = 30,
        cooldown_s: float = 5.0,
    ):
        self.output_dir = os.path.abspath(output_dir)
        self.buffer_seconds = float(buffer_seconds)
        self.max_events = int(max_events)
        self.cooldown_s = float(cooldown_s)

        self._lock = threading.Lock()
        self._ring: deque = deque(maxlen=max(16, int(maxlen)))
        self._last_flush_by_reason: Dict[str, float] = {}
        self._last_any_flush_t: float = 0.0

        self._queue: queue.Queue = queue.Queue(maxsize=16)
        self._running = True
        self._flush_seq = 0
        self._total_dumps = 0
        self._last_saved_reason = ""
        self._last_saved_path = ""

        self._worker = threading.Thread(
            target=self._writer_loop,
            name="FlightTraceLoggerWriter",
            daemon=True,
        )
        self._worker.start()

    def record_tick(self, frame_entry: Dict[str, Any]) -> None:
        """Append one scan-cycle frame into the RAM ring buffer (O(1), non-blocking)."""
        if not isinstance(frame_entry, dict):
            return
        now = float(frame_entry.get("t", time.time()) or time.time())
        cutoff = now - self.buffer_seconds
        with self._lock:
            self._ring.append(frame_entry)
            while len(self._ring) > 1 and float(self._ring[0].get("t", now)) < cutoff:
                self._ring.popleft()

    def can_flush(self, reason: str, now: Optional[float] = None, force: bool = False) -> bool:
        """Return True if trigger is outside cooldown and queue is ready."""
        if not self._running:
            return False
        if force:
            return True
        now_t = time.time() if now is None else float(now)
        with self._lock:
            last_reason_t = self._last_flush_by_reason.get(reason, 0.0)
            if (now_t - last_reason_t) < self.cooldown_s:
                return False
            if (now_t - self._last_any_flush_t) < 2.0:
                return False
            return True

    def request_flush(
        self,
        reason: str,
        meta: Optional[Dict[str, Any]] = None,
        deep_raw: Optional[Dict[str, Any]] = None,
        raw_trace: Optional[List[Dict[str, Any]]] = None,
        force: bool = False,
    ) -> bool:
        """Snapshot the current ring buffer and enqueue an async disk write."""
        if not self._running:
            return False
        now_t = time.time()
        safe_reason = "".join(
            c if (c.isalnum() or c in "-_") else "_" for c in (reason or "event")
        ).strip("_") or "event"

        with self._lock:
            if not force:
                if (now_t - self._last_flush_by_reason.get(safe_reason, 0.0)) < self.cooldown_s:
                    return False
                if (now_t - self._last_any_flush_t) < 2.0:
                    return False
            self._last_flush_by_reason[safe_reason] = now_t
            self._last_any_flush_t = now_t
            timeline = list(self._ring)

        job = {
            "reason": safe_reason,
            "t": now_t,
            "meta": dict(meta or {}),
            "timeline": timeline,
            "deep_raw": deep_raw,
            "raw_trace": list(raw_trace) if raw_trace is not None else None,
        }
        try:
            self._queue.put_nowait(job)
            return True
        except queue.Full:
            return False

    def get_status(self) -> Dict[str, Any]:
        """Return lightweight status dict safe for DataPumpWorker / FrameSnapshot."""
        with self._lock:
            return {
                "seq": self._flush_seq,
                "total_dumps": self._total_dumps,
                "last_reason": self._last_saved_reason,
                "last_path": self._last_saved_path,
                "ring_len": len(self._ring),
            }

    def _writer_loop(self) -> None:
        while self._running or not self._queue.empty():
            try:
                job = self._queue.get(timeout=0.15)
            except queue.Empty:
                continue
            try:
                self._write_event_bundle(job)
            except Exception:
                pass
            finally:
                self._queue.task_done()

    def _write_event_bundle(self, job: Dict[str, Any]) -> None:
        os.makedirs(self.output_dir, exist_ok=True)
        ts_str = datetime.fromtimestamp(job["t"]).strftime("%Y%m%d_%H%M%S_%f")[:-3]
        dir_name = f"{ts_str}_{job['reason']}"
        event_dir = os.path.join(self.output_dir, dir_name)
        os.makedirs(event_dir, exist_ok=True)

        timeline: List[Dict[str, Any]] = job.get("timeline") or []
        timeline_path = os.path.join(event_dir, "timeline.jsonl")
        with open(timeline_path, "w", encoding="utf-8") as f:
            for item in timeline:
                f.write(json.dumps(item, default=_json_default, ensure_ascii=False) + "\n")

        deep_raw = job.get("deep_raw")
        if deep_raw is not None:
            deep_path = os.path.join(event_dir, "deep_raw_snapshot.json")
            with open(deep_path, "w", encoding="utf-8") as f:
                json.dump(deep_raw, f, indent=2, default=_json_default, ensure_ascii=False)

        raw_trace = job.get("raw_trace")
        if raw_trace is not None:
            raw_bin_path = os.path.join(event_dir, "missile_structs.bin")
            raw_index_path = os.path.join(event_dir, "missile_structs_index.jsonl")
            byte_offset = 0
            with open(raw_bin_path, "wb") as raw_bin, open(raw_index_path, "w", encoding="utf-8") as raw_index:
                for sample in raw_trace:
                    raw_bytes = bytes(sample.get("raw", b"") or b"")
                    guidance_bytes = bytes(sample.get("guidance_raw", b"") or b"")
                    index_entry = {
                        key: value for key, value in sample.items()
                        if key not in ("raw", "guidance_raw", "monotonic_t")
                    }
                    index_entry["byte_offset"] = byte_offset
                    index_entry["byte_length"] = len(raw_bytes)
                    index_entry["guidance_byte_offset"] = byte_offset + len(raw_bytes)
                    index_entry["guidance_byte_length"] = len(guidance_bytes)
                    index_entry["monotonic_t"] = sample.get("monotonic_t")
                    raw_bin.write(raw_bytes)
                    raw_bin.write(guidance_bytes)
                    raw_index.write(
                        json.dumps(index_entry, default=_json_default, ensure_ascii=False) + "\n"
                    )
                    byte_offset += len(raw_bytes) + len(guidance_bytes)
            job["raw_trace_summary"] = {
                "samples": len(raw_trace),
                "bytes": byte_offset,
                "data_file": os.path.basename(raw_bin_path),
                "index_file": os.path.basename(raw_index_path),
                "state_over_32_samples": sum(
                    1 for sample in raw_trace
                    if sample.get("reject_reason") == "state_over_32"
                ),
                "rejected_guidance_samples": sum(
                    1 for sample in raw_trace
                    if sample.get("candidate_decision") == "rejected"
                    and int(sample.get("guidance_length", 0) or 0) > 0
                ),
            }

        summary_path = os.path.join(event_dir, "summary.md")
        self._write_summary_md(summary_path, job, event_dir)

        _safe_chmod_tree(self.output_dir)
        self._rotate_old_events()

        with self._lock:
            self._flush_seq += 1
            self._total_dumps += 1
            self._last_saved_reason = job["reason"]
            self._last_saved_path = event_dir

    def _write_summary_md(self, path: str, job: Dict[str, Any], event_dir: str) -> None:
        timeline: List[Dict[str, Any]] = job.get("timeline") or []
        meta = job.get("meta") or {}
        deep_raw = job.get("deep_raw") or {}

        accepted_by_ptr: Dict[str, Dict[str, Any]] = {}
        rejected_by_key: Dict[str, Dict[str, Any]] = {}
        sam_units_seen: Dict[str, Dict[str, Any]] = {}
        decisions_by_ptr: Dict[str, Dict[str, Any]] = {}
        terminal_by_ptr: Dict[str, Dict[str, Any]] = {}
        unit_trace_by_id: Dict[int, Dict[str, Any]] = {}
        missile_target_ids = set()

        for frame in timeline:
            for unit in frame.get("unit_trace") or []:
                try:
                    unit_id = int(unit.get("unit_id") or 0)
                except (TypeError, ValueError, OverflowError):
                    unit_id = 0
                if unit_id <= 0:
                    continue
                record = unit_trace_by_id.get(unit_id)
                if record is None:
                    record = {
                        "first": unit,
                        "first_t": frame.get("t"),
                        "last": unit,
                        "last_t": frame.get("t"),
                        "samples": 0,
                    }
                    unit_trace_by_id[unit_id] = record
                record["last"] = unit
                record["last_t"] = frame.get("t")
                record["samples"] += 1

            for ptr, terminal in (frame.get("missile_terminal_entities") or {}).items():
                ptr_s = str(ptr)
                terminal = terminal if isinstance(terminal, dict) else {}
                record = terminal_by_ptr.setdefault(ptr_s, {
                    "entity_id": terminal.get("entity_id", 0),
                    "reason": terminal.get("reason", ""),
                    "count": 0,
                })
                record["entity_id"] = terminal.get("entity_id", record.get("entity_id", 0))
                record["reason"] = terminal.get("reason", record.get("reason", ""))
                record["count"] += 1

            for m in frame.get("accepted_missiles") or []:
                ptr_s = str(m.get("ptr", ""))
                try:
                    target_id = int(m.get("target_id") or 0)
                except (TypeError, ValueError, OverflowError):
                    target_id = 0
                if target_id > 0:
                    missile_target_ids.add(target_id)
                prev = accepted_by_ptr.get(ptr_s)
                if prev is None or float(m.get("speed", 0.0)) >= float(prev.get("speed", 0.0)):
                    accepted_by_ptr[ptr_s] = m

            for r in frame.get("rejected_candidates") or []:
                key = f"{r.get('ptr')}:{r.get('reason')}"
                rec = rejected_by_key.get(key)
                if rec is None:
                    rejected_by_key[key] = dict(r, count=1)
                else:
                    rec["count"] = rec.get("count", 1) + 1

            for su in frame.get("near_sam_units") or []:
                u_key = str(su.get("ptr", su.get("name", "")))
                prev_su = sam_units_seen.get(u_key)
                aim_deg = su.get("aim_angle_deg")
                if prev_su is None:
                    sam_units_seen[u_key] = dict(su, min_aim_deg=aim_deg)
                else:
                    prev_su["dist"] = su.get("dist", prev_su.get("dist"))
                    if aim_deg is not None and (
                        prev_su.get("min_aim_deg") is None or aim_deg < prev_su["min_aim_deg"]
                    ):
                        prev_su["min_aim_deg"] = aim_deg

            for dec in frame.get("overlay_decisions") or []:
                decisions_by_ptr[str(dec.get("ptr", ""))] = dec

        last_frame = timeline[-1] if timeline else {}
        lines = [
            f"# Missile Flight Trace Event: `{job['reason']}`",
            "",
            f"- **Recorded At:** {datetime.fromtimestamp(job['t']).strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]}",
            f"- **Event Dir:** `{event_dir}`",
            f"- **Ring Frames:** {len(timeline)} (~{self.buffer_seconds:.0f}s window)",
            f"- **Aircraft:** `{meta.get('aircraft_name') or last_frame.get('my_name') or 'Unknown'}` (air={meta.get('my_is_air', last_frame.get('my_is_air'))}, dead={last_frame.get('my_is_dead')})",
            f"- **Player Pos:** `{last_frame.get('my_pos')}`",
            f"- **ECS State:** `{last_frame.get('ecs_state', '')}` | **PROJ_LIST:** cnt={last_frame.get('proj_cnt')} cap={last_frame.get('proj_cap')}",
        ]
        if meta:
            lines.append(f"- **Trigger Meta:** `{json.dumps(meta, default=_json_default, ensure_ascii=False)}`")
        lines.extend(["", "## Pipeline Funnel Summary", ""])
        lines.append(f"- Accepted Missiles Seen: **{len(accepted_by_ptr)}**")
        lines.append(f"- Rejected ECS/PROJ_LIST Candidates: **{len(rejected_by_key)}**")
        lines.append(f"- Overlay Evaluated Missiles: **{len(decisions_by_ptr)}**")
        lines.append(f"- Terminal Missile Transitions: **{len(terminal_by_ptr)}**")
        lines.append(f"- Unit IDs Traced: **{len(unit_trace_by_id)}**")
        lines.append(f"- Nearby Enemy SAM/SPAA Units: **{len(sam_units_seen)}**")

        if missile_target_ids:
            last_frame_unit_ids = {
                int(unit.get("unit_id") or 0)
                for unit in (last_frame.get("unit_trace") or [])
                if int(unit.get("unit_id") or 0) > 0
            }
            lines.extend([
                "",
                "## Missile Target Unit Trace",
                "",
                "| Target ID | Unit | Team | Air | Samples | First State | Last State | Last Seen | Present at F7 End | First Pos | Last Pos |",
                "|---:|---|---:|:---:|---:|---:|---:|---|:---:|---|---|",
            ])
            for target_id in sorted(missile_target_ids):
                unit_record = unit_trace_by_id.get(target_id)
                if unit_record is None:
                    lines.append(
                        f"| {target_id} | not observed | - | - | 0 | - | - | - | No | - | - |"
                    )
                    continue
                first = unit_record["first"]
                last = unit_record["last"]
                first_pos = json.dumps(first.get("pos"), ensure_ascii=False)
                last_pos = json.dumps(last.get("pos"), ensure_ascii=False)
                last_seen_t = unit_record.get("last_t")
                last_seen = (
                    datetime.fromtimestamp(float(last_seen_t)).strftime("%H:%M:%S.%f")[:-3]
                    if last_seen_t is not None else "-"
                )
                lines.append(
                    f"| {target_id} | `{last.get('name') or first.get('name') or ''}` | "
                    f"{last.get('team', '-') } | {last.get('is_air', '-')} | {unit_record['samples']} | "
                    f"{first.get('state', '-')} | {last.get('state', '-')} | {last_seen} | "
                    f"{'Yes' if target_id in last_frame_unit_ids else 'No'} | "
                    f"`{first_pos}` | `{last_pos}` |"
                )

        if terminal_by_ptr:
            lines.extend([
                "",
                "## Terminal Missile Transitions",
                "",
                "| Ptr | EID | Reason | Samples |",
                "|---|---:|---|---:|",
            ])
            for ptr_s, terminal in terminal_by_ptr.items():
                lines.append(
                    f"| `{ptr_s}` | {terminal.get('entity_id', 0)} | "
                    f"`{terminal.get('reason', '')}` | {terminal.get('count', 0)} |"
                )

        if sam_units_seen:
            lines.extend([
                "",
                "## Nearby Enemy SAM / SPAA Units",
                "",
                "| Unit Ptr | Name | Dist (m) | Min Aim Angle (deg) | Aiming Me |",
                "|---|---|---|---|---|",
            ])
            for su in sam_units_seen.values():
                min_ang = su.get("min_aim_deg")
                ang_s = f"{min_ang:.1f}" if isinstance(min_ang, (int, float)) else "-"
                lines.append(
                    f"| `{su.get('ptr')}` | `{su.get('name')}` | {su.get('dist', 0.0):.1f} | {ang_s} | {su.get('is_aiming_me')} |"
                )

        if rejected_by_key:
            lines.extend([
                "",
                "## Rejected Projectile Candidates",
                "",
                "| Ptr | Source | Node | Reason | Name | Speed (m/s) | Phase/Alt | State | EID | Owner | Tracking | TargetID | Count |",
                "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
            ])
            for r in list(rejected_by_key.values())[:60]:
                lines.append(
                    f"| `{r.get('ptr')}` | {r.get('source')} | {r.get('entry_idx')} | `{r.get('reason')}` | "
                    f"`{r.get('name') or ''}` | {r.get('speed', 0.0):.1f} | {r.get('phase')}/{r.get('phase_alt')} | "
                    f"{r.get('state')} | {r.get('eid')} | `{r.get('owner')}` | {r.get('g_tracking')} | "
                    f"{r.get('g_target_id')} | {r.get('count', 1)} |"
                )

        if accepted_by_ptr or decisions_by_ptr:
            lines.extend([
                "",
                "## Accepted Missiles & Overlay Decisions",
                "",
                "| Ptr | Name | Profile | Speed | Track | TargetID | Threat | Passed | Pass Reason | SAM | SACLOS | HasGuid | Aiming | AutoCM |",
                "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
            ])
            all_ptrs = list(dict.fromkeys(list(accepted_by_ptr.keys()) + list(decisions_by_ptr.keys())))
            for p_key in all_ptrs[:60]:
                m = accepted_by_ptr.get(p_key, {})
                d = decisions_by_ptr.get(p_key, {})
                lines.append(
                    f"| `{p_key}` | `{d.get('name') or m.get('name') or ''}` | {m.get('profile', d.get('profile', ''))} | "
                    f"{d.get('speed', m.get('speed', 0.0)):.1f} | {m.get('tracking', '-')} | {d.get('target_id', m.get('target_id', '-'))} | "
                    f"{d.get('threat_to_me', '-')} | {d.get('auto_cm_passed_by', '-')} | "
                    f"{d.get('auto_cm_pass_suppression_reason', '')} | {d.get('is_sam', '-')} | {d.get('is_saclos', '-')} | "
                    f"{d.get('has_guidance', '-')} | {d.get('shooter_aiming_me', '-')} | {d.get('auto_cm_stage', '-')} |"
                )

        if deep_raw:
            suspicious = deep_raw.get("suspicious_structs") or []
            lines.extend([
                "",
                "## Deep Raw Memory Snapshot",
                "",
                f"- `OFF_PROJ_LIST`: cnt={deep_raw.get('proj_cnt')} cap={deep_raw.get('proj_cap')} ptrs={len(deep_raw.get('proj_ptrs') or [])}",
                f"- Active ECS Nodes Scanned: {deep_raw.get('active_ecs_nodes', 0)}",
                f"- Suspicious/Unparsed Structs Captured: **{len(suspicious)}** (see `deep_raw_snapshot.json`)",
            ])

        raw_trace_summary = job.get("raw_trace_summary") or {}
        if raw_trace_summary:
            lines.extend([
                "",
                "## Raw Missile Struct Trace",
                "",
                f"- Samples: **{raw_trace_summary.get('samples', 0)}**",
                f"- Raw bytes: **{raw_trace_summary.get('bytes', 0)}**",
                f"- `state_over_32` samples: **{raw_trace_summary.get('state_over_32_samples', 0)}**; rejected samples with guidance bytes: **{raw_trace_summary.get('rejected_guidance_samples', 0)}**",
                f"- Data: `{raw_trace_summary.get('data_file')}`",
                f"- Index: `{raw_trace_summary.get('index_file')}` (byte offsets for missile/guidance bytes and decoded phase/position fields)",
            ])

        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    def _rotate_old_events(self) -> None:
        if self.max_events <= 0 or not os.path.isdir(self.output_dir):
            return
        try:
            entries = sorted(
                d for d in os.listdir(self.output_dir)
                if os.path.isdir(os.path.join(self.output_dir, d))
            )
            excess = len(entries) - self.max_events
            # Keep the most useful forensic captures even when routine
            # rejected-candidate events fill the rotation limit.
            protected_reasons = ("manual_f7", "player_died", "unalerted_close_missile")
            rotatable = [
                name for name in entries
                if not any(name.endswith(f"_{reason}") for reason in protected_reasons)
            ]
            for old_name in rotatable[: max(0, excess)]:
                shutil.rmtree(os.path.join(self.output_dir, old_name), ignore_errors=True)
        except Exception:
            pass

    def close(self, timeout: float = 2.0) -> None:
        self._running = False
        if self._worker.is_alive():
            self._worker.join(timeout=timeout)

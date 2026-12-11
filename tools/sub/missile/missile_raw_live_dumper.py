#!/usr/bin/env python3
"""Read-only live capture of raw projectile structs and production scanner verdicts.

Each JSONL record points to a complete 0x820-byte struct in structs.bin. The
capture intentionally labels offset 0x420 as raw data; it does not assume that
the value is a detonation flag.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import struct
import sys
import time
from collections import defaultdict

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import src.utils.mul as mul
from src.utils.missile import MissileScanner
from src.utils.missile_telemetry import RawECSScanner
from src.utils.scanner import MemoryScanner, get_game_base_address, get_game_pid, init_dynamic_offsets


STRUCT_SIZE = 0x820
RAW_WINDOWS = {
    "header_000_060": (0x000, 0x060),
    "kinematics_220_280": (0x220, 0x280),
    "field_400_450": (0x400, 0x450),
    "phase_area_4c0_530": (0x4C0, 0x530),
    "guidance_680_700": (0x680, 0x700),
    "props_700_780": (0x700, 0x780),
}


def _u32(data: bytes, offset: int) -> int | None:
    if len(data) < offset + 4:
        return None
    return struct.unpack_from("<I", data, offset)[0]


def _u64(data: bytes, offset: int) -> int | None:
    if len(data) < offset + 8:
        return None
    return struct.unpack_from("<Q", data, offset)[0]


def _vec3(data: bytes, offset: int):
    if len(data) < offset + 12:
        return None
    values = struct.unpack_from("<fff", data, offset)
    return [round(float(v), 4) if math.isfinite(v) else None for v in values]


def _as_hex(value):
    return hex(value) if value else "0x0"


def _ptr_key(value):
    try:
        return int(value, 16) if isinstance(value, str) else int(value)
    except (TypeError, ValueError):
        return 0


def _offsets():
    return {
        "entity_id": int(getattr(mul, "OFF_RKT_ENTITY_ID", 0x40)),
        "owner": int(getattr(mul, "OFF_RKT_OWNER", 0x50)),
        "state": int(getattr(mul, "OFF_RKT_STATE", 0x94)),
        "position": int(getattr(mul, "OFF_RKT_POS", 0x23C)),
        "velocity": int(getattr(mul, "OFF_RKT_VEL", 0x258)),
        "phase": int(getattr(mul, "OFF_RKT_PHASE", 0x4E8)),
        "phase_alt": int(getattr(mul, "OFF_RKT_PHASE_ALT", 0x44)),
        "guidance": int(getattr(mul, "OFF_RKT_GUIDANCE", 0x6B0)),
        "alive": int(getattr(mul, "OFF_RKT_ALIVE", 0x6F8)),
        "props": int(getattr(mul, "OFF_RKT_PROPS", 0x740)),
    }


def _raw_fields(header: bytes, offsets: dict) -> dict:
    pos = _vec3(header, offsets["position"])
    vel = _vec3(header, offsets["velocity"])
    speed = None
    if pos is not None and vel is not None and all(v is not None for v in vel):
        speed = round(math.sqrt(sum(v * v for v in vel)), 4)

    phase_candidates = {}
    for off in sorted({offsets["phase"], offsets["phase_alt"], 0x4E0, 0x4E8, 0x4F0, 0x44}):
        value = _u32(header, off)
        if value is not None:
            phase_candidates[hex(off)] = value

    det_qword = _u64(header, 0x420)
    return {
        "entity_id_raw": _u32(header, offsets["entity_id"]),
        "owner_raw": _as_hex(_u64(header, offsets["owner"]) or 0),
        "state_raw_u8": header[offsets["state"]] if len(header) > offsets["state"] else None,
        "position_raw": pos,
        "velocity_raw": vel,
        "speed_raw": speed,
        "phase_candidates_u32": phase_candidates,
        "alive_candidate_u32": _u32(header, offsets["alive"]),
        "guidance_pointer_candidate": _as_hex(_u64(header, offsets["guidance"]) or 0),
        "props_pointer_candidate": _as_hex(_u64(header, offsets["props"]) or 0),
        "raw_0x420": {
            "bytes": header[0x420:0x428].hex() if len(header) >= 0x428 else "",
            "u32": _u32(header, 0x420),
            "u64": _as_hex(det_qword or 0),
            "looks_like_pointer": bool(det_qword and mul.is_valid_ptr(det_qword)),
        },
        "raw_windows_hex": {
            name: header[start:end].hex()
            for name, (start, end) in RAW_WINDOWS.items()
            if len(header) >= end
        },
    }


def _is_interesting(candidate: dict, header: bytes, decision: dict, offsets: dict, include_all: bool) -> bool:
    if include_all or decision.get("status") != "NO_PRODUCTION_DECISION_THIS_SCAN":
        return True
    if candidate.get("name") or float(candidate.get("speed", 0.0) or 0.0) >= 10.0:
        return True
    if header:
        for off in {offsets["phase"], offsets["phase_alt"], 0x4E0, 0x4E8, 0x4F0, 0x44}:
            if _u32(header, off) in (3, 6):
                return True
    return False


def _production_decisions(scanner: MissileScanner, memory, base: int):
    rejects = []
    visits = defaultdict(list)
    scan_error = None
    original_check = scanner._check_rocket

    # Capture which pointers production actually visited, including early-return
    # paths (for example phase 6) that do not currently append a reject record.
    def tracked_check(memory_scanner, ptr, entry_idx, reject_log=None, source_label="ecs"):
        reject_count_before = len(reject_log) if reject_log is not None else 0
        try:
            result = original_check(
                memory_scanner,
                ptr,
                entry_idx,
                reject_log=reject_log,
                source_label=source_label,
            )
        except Exception as exc:
            visits[int(ptr)].append({
                "source": source_label,
                "entry_idx": entry_idx,
                "outcome": "RAISED_EXCEPTION",
                "error": f"{type(exc).__name__}: {exc}",
            })
            raise

        new_rejects = reject_log[reject_count_before:] if reject_log is not None else []
        visit = {
            "source": source_label,
            "entry_idx": entry_idx,
            "outcome": "ACCEPTED" if result is not None and getattr(result, "name", "") else "RETURNED_NONE",
            "logged_reject_reasons": [item.get("reason") for item in new_rejects],
        }
        if result is not None and getattr(result, "name", ""):
            visit["accepted_name"] = result.name
        visits[int(ptr)].append(visit)
        return result

    scanner._check_rocket = tracked_check
    try:
        found = scanner.scan(memory, base, reject_log=rejects)
    except Exception as exc:  # Keep the capture useful if a production scan has a transient read issue.
        found = None
        scan_error = f"{type(exc).__name__}: {exc}"
    finally:
        scanner._check_rocket = original_check

    by_ptr = defaultdict(list)
    for item in rejects:
        ptr = _ptr_key(item.get("ptr"))
        if ptr:
            by_ptr[ptr].append(item)

    accepted = {}
    for missile in found or []:
        accepted[int(missile.ptr)] = {
            "name": missile.name,
            "pos": list(missile.pos),
            "vel": list(missile.vel),
            "speed": round(float(missile.speed), 3),
            "phase": int(missile.phase),
            "detonated_flag_raw": int(missile.detonated_flag_raw),
            "entity_id": int(missile.entity_id),
        }
    return accepted, by_ptr, visits, scan_error


def _verdict(ptr: int, accepted: dict, rejected: dict, visits: dict):
    accepted_item = accepted.get(ptr)
    reject_items = rejected.get(ptr, [])
    visit_items = visits.get(ptr, [])
    if accepted_item and reject_items:
        status = "MIXED_ACCEPT_AND_REJECT"
    elif accepted_item:
        status = "ACCEPTED"
    elif reject_items:
        status = "REJECTED"
    elif visit_items:
        status = "REJECTED_WITHOUT_REASON_LOG"
    else:
        status = "NO_PRODUCTION_DECISION_THIS_SCAN"
    return {
        "status": status,
        "accepted_info": accepted_item,
        "scanner_visits": visit_items,
        "rejects": [
            {
                "source": item.get("source"),
                "entry_idx": item.get("entry_idx"),
                "reason": item.get("reason"),
                "phase": item.get("phase"),
                "phase_alt": item.get("phase_alt"),
                "detonated_flag_raw": item.get("detonated_flag_raw"),
                "name": item.get("name"),
                "speed": item.get("speed"),
            }
            for item in reject_items
        ],
    }


def main():
    parser = argparse.ArgumentParser(
        description="Read-only live raw missile struct capture plus exact MissileScanner accept/reject decisions."
    )
    parser.add_argument("--output", help="Output directory (default: logs/missile_raw_live_<timestamp>)")
    parser.add_argument("--interval", type=float, default=0.10, help="Seconds between samples (default: 0.10)")
    parser.add_argument("--duration", type=float, default=0.0, help="Stop after N seconds; 0 means run until Ctrl+C")
    parser.add_argument("--max-entries", type=int, default=500, help="ECS node entries to scan (default: 500)")
    parser.add_argument("--max-records-per-scan", type=int, default=256, help="Maximum structs saved per scan")
    parser.add_argument("--all-candidates", action="store_true", help="Save all raw candidates instead of only likely projectiles")
    args = parser.parse_args()

    if args.interval < 0.03:
        parser.error("--interval must be at least 0.03 seconds to respect the production scanner throttle")
    if args.duration < 0 or args.max_entries < 1 or args.max_records_per_scan < 1:
        parser.error("duration must be non-negative and entry/record limits must be positive")

    pid = get_game_pid()
    base = get_game_base_address(pid)
    if not base:
        raise RuntimeError(f"Could not find the aces module base for PID {pid}")

    memory = MemoryScanner(pid)
    raw_scanner = RawECSScanner()
    production_scanner = MissileScanner()
    init_dynamic_offsets(memory, base)

    session = time.strftime("%Y%m%d_%H%M%S")
    output_dir = os.path.abspath(args.output or os.path.join(PROJECT_ROOT, "logs", f"missile_raw_live_{session}"))
    os.makedirs(output_dir, exist_ok=True)
    index_path = os.path.join(output_dir, "index.jsonl")
    binary_path = os.path.join(output_dir, "structs.bin")
    meta_path = os.path.join(output_dir, "session.json")
    meta = {
        "format": "ebpf_wt_missile_raw_live_v1",
        "created_local": time.strftime("%Y-%m-%d %H:%M:%S %z"),
        "pid": pid,
        "module_base": hex(base),
        "struct_size": STRUCT_SIZE,
        "interval_seconds": args.interval,
        "max_entries": args.max_entries,
        "max_records_per_scan": args.max_records_per_scan,
        "offsets_at_start": _offsets(),
        "notes": [
            "Read-only process memory capture; no game memory is written.",
            "Offset 0x420 is stored as raw bytes/u32/u64 and is not assumed to be a detonation flag.",
            "Each index.jsonl record references the corresponding full raw bytes in structs.bin.",
        ],
    }

    frames = 0
    records = 0
    binary_offset = 0
    start_time = time.monotonic()
    print(f"[+] PID={pid} base={hex(base)} output={output_dir}")
    print("[+] Read-only capture started; Ctrl+C stops it. Include flight, impact, and post-impact frames.")

    try:
        with open(meta_path, "w", encoding="utf-8") as meta_file, \
             open(index_path, "a", encoding="utf-8", buffering=1) as index_file, \
             open(binary_path, "ab") as raw_file:
            json.dump(meta, meta_file, ensure_ascii=False, indent=2)
            meta_file.write("\n")
            meta_file.flush()

            while True:
                tick_start = time.monotonic()
                if args.duration and tick_start - start_time >= args.duration:
                    break
                frames += 1

                candidates = raw_scanner.scan_all_raw_entities(memory, base, max_entries=args.max_entries)
                accepted, rejected, visits, scan_error = _production_decisions(production_scanner, memory, base)
                offsets = _offsets()

                prepared = []
                for candidate in candidates:
                    ptr = int(candidate.get("ptr", 0))
                    if not ptr:
                        continue
                    decision = _verdict(ptr, accepted, rejected, visits)
                    header = memory.read_mem(ptr, STRUCT_SIZE) or b""
                    if not _is_interesting(candidate, header, decision, offsets, args.all_candidates):
                        continue
                    prepared.append((candidate, ptr, decision, header))

                # Retain production rejects/accepts first if the per-scan capture cap is reached.
                prepared.sort(key=lambda row: row[2]["status"] == "NO_PRODUCTION_DECISION_THIS_SCAN")
                prepared = prepared[: args.max_records_per_scan]

                for candidate, ptr, decision, header in prepared:
                    raw_offset = None
                    raw_size = len(header)
                    if header:
                        raw_offset = binary_offset
                        raw_file.write(header)
                        binary_offset += raw_size

                    fields = _raw_fields(header, offsets) if header else {}
                    record = {
                        "frame": frames,
                        "timestamp_unix": time.time(),
                        "elapsed_seconds": round(time.monotonic() - start_time, 3),
                        "ptr": hex(ptr),
                        "source": candidate.get("source"),
                        "entry_idx": candidate.get("entry_idx"),
                        "slot_idx": candidate.get("slot_idx"),
                        "name_from_raw_scanner": candidate.get("name", ""),
                        "seeker_from_raw_scanner": {
                            "type": candidate.get("seeker_type"),
                            "guidance_ptr": _as_hex(int(candidate.get("guid") or 0)),
                            "locked": candidate.get("g_locked"),
                            "tracking": candidate.get("g_tracking"),
                            "target_id": candidate.get("g_target_id"),
                            "is_guided": candidate.get("is_guided"),
                        },
                        "raw_candidate_verdict": candidate.get("esp_verdict"),
                        "raw_candidate_reject_reason": candidate.get("reject_reason"),
                        "production_scanner": decision,
                        "offsets": offsets,
                        **fields,
                        "raw_struct": {
                            "file": "structs.bin",
                            "offset": raw_offset,
                            "size": raw_size,
                        },
                    }
                    index_file.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
                    records += 1

                raw_file.flush()
                index_file.flush()

                now = time.monotonic()
                if now - getattr(main, "_last_status", 0.0) >= 2.0:
                    print(
                        f"[live] frame={frames} raw_candidates={len(candidates)} saved={len(prepared)} "
                        f"accepted={len(accepted)} rejected_ptrs={len(rejected)} total_records={records}"
                        + (f" scan_error={scan_error}" if scan_error else "")
                    )
                    main._last_status = now

                remaining = args.interval - (time.monotonic() - tick_start)
                if remaining > 0:
                    time.sleep(remaining)

    except KeyboardInterrupt:
        print("\n[+] Capture stopped by user.")
    finally:
        memory.close()
        meta["finished_local"] = time.strftime("%Y-%m-%d %H:%M:%S %z")
        meta["frames"] = frames
        meta["records"] = records
        meta["binary_bytes"] = binary_offset
        try:
            with open(meta_path, "w", encoding="utf-8") as meta_file:
                json.dump(meta, meta_file, ensure_ascii=False, indent=2)
                meta_file.write("\n")
        except OSError as exc:
            print(f"[!] Could not finalize session metadata: {exc}")
        print(f"[+] Saved {records} raw records across {frames} frames in {output_dir}")
        print(f"[+] Index: {index_path}")
        print(f"[+] Struct bytes: {binary_path}")


if __name__ == "__main__":
    main()

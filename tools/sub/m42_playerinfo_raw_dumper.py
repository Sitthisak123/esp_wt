#!/usr/bin/env python3
"""Read-only raw-memory dumper for M42 unit PlayerInfo layout investigation.

This script does not call init_dynamic_offsets() and never writes game memory
or project persistence files. It emits JSON Lines to stdout or --output.
"""

import argparse
import json
import os
import struct
import sys
import time
from datetime import datetime, timezone

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.utils.scanner import MemoryScanner, get_game_base_address, get_game_pid
import src.utils.mul as mul


DEFAULT_IDENTITY_OFFSET = 0xB0
DEFAULT_RAW_START = 0x0
DEFAULT_RAW_SIZE = 0x900


def _read_exact(scanner, address, size):
    try:
        raw = scanner.read_mem(int(address), int(size))
    except Exception:
        return b""
    return bytes(raw) if raw and len(raw) >= size else b""


def _read_u64(scanner, address):
    raw = _read_exact(scanner, address, 8)
    return struct.unpack("<Q", raw)[0] if raw else 0


def _decode_fields(raw, raw_start, identity_offset):
    fields = {}
    inspect_start = max(raw_start, identity_offset - 0x18)
    inspect_end = min(raw_start + len(raw), identity_offset + 0x20)
    for offset in range(inspect_start, inspect_end, 4):
        local = offset - raw_start
        cell = raw[local:local + 8]
        if len(cell) < 8:
            continue
        fields[hex(offset)] = {
            "bytes": cell.hex(),
            "u32": struct.unpack_from("<I", cell, 0)[0],
            "i32": struct.unpack_from("<i", cell, 0)[0],
            "u64": struct.unpack_from("<Q", cell, 0)[0],
            "f32": struct.unpack_from("<f", cell, 0)[0],
        }
    return fields


def _is_m42(profile, dna, status_name):
    blob = " ".join((
        str(status_name or ""),
        str((profile or {}).get("short_name") or ""),
        str((profile or {}).get("unit_key") or ""),
        str((profile or {}).get("path") or ""),
        str((dna or {}).get("short_name") or ""),
        str((dna or {}).get("name_key") or ""),
    )).lower()
    return "m42" in blob or "us_m42_duster" in blob


def build_frame(scanner, pid, base_address, identity_offset, raw_start, raw_size):
    cgame_base = mul.get_cgame_base(scanner, base_address)
    my_unit, my_team = mul.get_local_team(scanner, base_address)
    units = mul.get_all_units(scanner, cgame_base) if cgame_base else []
    records = []

    for unit_ptr, is_air in units:
        try:
            status = mul.get_unit_status(scanner, unit_ptr) or (0, -1, "", -1)
            team, state, status_name, reload_value = status
            profile = mul.get_unit_filter_profile(scanner, unit_ptr) or {}
            dna = mul.get_unit_detailed_dna(scanner, unit_ptr) or {}
            if not _is_m42(profile, dna, status_name):
                continue

            player_info_ptr = _read_u64(scanner, unit_ptr + mul.OFF_PLAYER_INFO)
            info_ptr = _read_u64(scanner, unit_ptr + mul.OFF_UNIT_INFO)
            unit_state_raw = _read_exact(scanner, unit_ptr + mul.OFF_UNIT_STATE, 2)
            state_raw = struct.unpack("<H", unit_state_raw)[0] if unit_state_raw else None
            pos = mul.get_unit_pos(scanner, unit_ptr)

            player_info_raw = b""
            if mul.is_valid_ptr(player_info_ptr):
                player_info_raw = _read_exact(
                    scanner,
                    player_info_ptr + raw_start,
                    raw_size,
                )

            member_local = identity_offset - raw_start
            member_bytes = (
                player_info_raw[member_local:member_local + 8]
                if 0 <= member_local and member_local + 8 <= len(player_info_raw)
                else b""
            )
            member_u64 = struct.unpack("<Q", member_bytes)[0] if len(member_bytes) == 8 else None
            member_u32 = struct.unpack("<I", member_bytes[:4])[0] if len(member_bytes) >= 4 else None

            unit_ptr_raw = _read_exact(
                scanner,
                unit_ptr + max(0, mul.OFF_PLAYER_INFO - 0x20),
                0x40,
            )
            records.append({
                "unit_ptr": hex(unit_ptr),
                "unit_id": mul.get_unit_id(scanner, unit_ptr),
                "team": int(team),
                "player_team": int(my_team),
                "state_api": int(state),
                "state_raw_u16": state_raw,
                "status_name": str(status_name or ""),
                "short_name": str(dna.get("short_name") or profile.get("short_name") or ""),
                "unit_key": str(profile.get("unit_key") or dna.get("name_key") or ""),
                "profile_path": str(profile.get("path") or ""),
                "is_air": bool(is_air),
                "position": [float(v) for v in pos] if pos else None,
                "player_info_ptr": hex(player_info_ptr) if player_info_ptr else "0x0",
                "player_info_ptr_valid": bool(mul.is_valid_ptr(player_info_ptr)),
                "unit_info_ptr": hex(info_ptr) if info_ptr else "0x0",
                "unit_player_info_field_offset": hex(mul.OFF_PLAYER_INFO),
                "unit_bytes_near_player_info": unit_ptr_raw.hex() if unit_ptr_raw else None,
                "player_identity_candidate_offset": hex(identity_offset),
                "player_identity_candidate_bytes": member_bytes.hex() if member_bytes else None,
                "player_identity_candidate_u32": member_u32,
                "player_identity_candidate_u64": member_u64,
                "player_info_raw_start": hex(raw_start),
                "player_info_raw_size": len(player_info_raw),
                "player_info_raw_hex": player_info_raw.hex() if player_info_raw else None,
                "player_info_fields_near_identity_candidate": _decode_fields(
                    player_info_raw,
                    raw_start,
                    identity_offset,
                ) if player_info_raw else {},
            })
        except Exception as exc:
            records.append({
                "unit_ptr": hex(unit_ptr),
                "error": f"{type(exc).__name__}: {exc}",
            })

    return {
        "kind": "frame",
        "timestamp": time.time(),
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "pid": int(pid),
        "base": hex(base_address),
        "cgame": hex(cgame_base) if cgame_base else "0x0",
        "unit_count": len(units),
        "m42_count": len(records),
        "player_identity_candidate_offset": hex(identity_offset),
        "raw_start": hex(raw_start),
        "raw_size": int(raw_size),
        "units": records,
    }


def main():
    parser = argparse.ArgumentParser(
        description="Read-only M42 PlayerInfo raw-byte dumper (JSON Lines)."
    )
    parser.add_argument("--watch", action="store_true", help="Keep sampling until Ctrl+C or --count is reached.")
    parser.add_argument("--interval", type=float, default=0.5, help="Seconds between samples in watch mode.")
    parser.add_argument("--count", type=int, default=0, help="Stop after this many frames; 0 means unlimited in watch mode.")
    parser.add_argument("--output", default="", help="Optional JSONL output path; default is stdout only.")
    parser.add_argument("--identity-offset", "--member-id-offset", dest="identity_offset", type=lambda x: int(x, 0), default=DEFAULT_IDENTITY_OFFSET, help="Candidate PlayerInfo identity field offset (default: 0xB0).")
    parser.add_argument("--raw-start", type=lambda x: int(x, 0), default=DEFAULT_RAW_START)
    parser.add_argument("--raw-size", type=lambda x: int(x, 0), default=DEFAULT_RAW_SIZE)
    args = parser.parse_args()

    try:
        pid = get_game_pid()
    except Exception as exc:
        print(json.dumps({"kind": "error", "error": str(exc)}, ensure_ascii=False))
        return 1

    base_address = get_game_base_address(pid)
    if not base_address:
        print(json.dumps({"kind": "error", "error": "Could not resolve aces base address", "pid": pid}))
        return 1

    try:
        scanner = MemoryScanner(pid)
    except PermissionError:
        print(json.dumps({
            "kind": "error",
            "error": f"Permission denied opening /proc/{pid}/mem",
            "hint": "Run with sudo so the dumper can read the game process.",
        }, ensure_ascii=False))
        return 2
    output = open(args.output, "a", encoding="utf-8") if args.output else sys.stdout
    sample_count = 0
    try:
        while True:
            frame = build_frame(
                scanner,
                pid,
                base_address,
                args.identity_offset,
                args.raw_start,
                args.raw_size,
            )
            output.write(json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n")
            output.flush()
            sample_count += 1
            if not args.watch or (args.count > 0 and sample_count >= args.count):
                break
            time.sleep(max(0.05, args.interval))
    except KeyboardInterrupt:
        pass
    finally:
        if output is not sys.stdout:
            output.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

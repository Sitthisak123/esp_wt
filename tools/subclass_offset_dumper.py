import os
import sys
import struct
import math
import time
from datetime import datetime
import json
import argparse

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.utils.scanner import MemoryScanner, get_game_pid, get_game_base_address, init_dynamic_offsets
import src.utils.mul as mul

SUBCLASS_PERSISTENCE_PATH = os.path.join(PROJECT_ROOT, "config", "ground_subclass_persistence.json")
DEFAULT_GAME_BINARY_PATH = "/home/xda-7/MyGames/WarThunder/linux64/aces"


def _get_binary_fingerprint(binary_path=DEFAULT_GAME_BINARY_PATH):
    try:
        real_path = os.path.realpath(binary_path)
        st = os.stat(real_path)
        return {
            "path": real_path,
            "size": int(st.st_size),
            "mtime_ns": int(st.st_mtime_ns),
        }
    except Exception:
        return None


def read_u32(scanner, addr):
    raw = scanner.read_mem(addr, 4)
    if not raw or len(raw) < 4:
        return 0
    return struct.unpack("<I", raw)[0]


def write_persistence(subclass_off, subclass_mask=0x1F00, confidence=0.95):
    doc = {
        "updated_at": datetime.now().isoformat(),
        "subclass_off": int(subclass_off),
        "subclass_mask": int(subclass_mask),
        "source": "subclass_offset_dumper",
        "updated_by_tool": "subclass_offset_dumper",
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
    os.makedirs(os.path.dirname(SUBCLASS_PERSISTENCE_PATH), exist_ok=True)
    with open(SUBCLASS_PERSISTENCE_PATH, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2, ensure_ascii=False)
    print(f"[+] Wrote Subclass Persistence -> {SUBCLASS_PERSISTENCE_PATH}")
    print(f"    subclass_off={hex(subclass_off)} | mask={hex(subclass_mask)} | conf={confidence}")


def find_subclass_offset(scanner, cgame_ptr):
    units = mul.get_all_units(scanner, cgame_ptr)
    if not units:
        return None

    # 1. 🎯 Ground-truth verification using known unit profiles
    known_vehicles = []
    for u_ptr, is_air in units:
        if is_air:
            continue
        dna = mul.get_unit_detailed_dna(scanner, u_ptr)
        name = (dna.get("name_key") or "").lower()
        fam = (dna.get("family") or "").lower()

        expected = None
        if "heavy_tank" in fam or "tiger" in name or "is_2" in name or "is_1" in name or "kv_" in name:
            expected = 0x400
        elif "spaa" in fam or "spaa" in name or "btr_152" in name or "lvkv" in name:
            expected = 0x1000
        elif "tank_destroyer" in fam or "su_152" in name or "asu_57" in name or "m36" in name or "2s1" in name:
            expected = 0x800
        elif "sdkfz_234" in name or "m24" in name or "pt_76" in name:
            expected = 0x100
        elif "panther" in name or "t_34_85" in name or "comet" in name or "sherman" in name:
            expected = 0x200

        if expected is not None:
            known_vehicles.append((u_ptr, expected))

    if known_vehicles:
        best_score = -1
        best_off = None
        for off in range(0xF40, 0xFA0, 4):
            score = 0
            for u_ptr, expected in known_vehicles:
                val = read_u32(scanner, u_ptr + off)
                if (val & 0x1F00) == expected:
                    score += 1
            if score > best_score:
                best_score = score
                best_off = off
        if best_off is not None and best_score >= max(1, int(len(known_vehicles) * 0.7)):
            return best_off

    # 2. Fallback heuristic: search status flag range (0xF40 - 0xFA0)
    valid_enums = {0x100, 0x200, 0x400, 0x800, 0x1000}
    candidate_maps = {}

    for u_ptr, is_air in units:
        if is_air:
            continue
        for off in range(0xF40, 0xFA0, 4):
            val = read_u32(scanner, u_ptr + off)
            masked = val & 0x1F00
            if masked in valid_enums:
                if off not in candidate_maps:
                    candidate_maps[off] = set()
                candidate_maps[off].add(masked)

    if not candidate_maps:
        return 0xF68

    best_off = max(candidate_maps, key=lambda o: (len(candidate_maps[o]), 1 if o == 0xF68 else 0))
    return best_off



def main():
    parser = argparse.ArgumentParser(description="Ground Subclass Offset Dumper & Persistence Generator")
    parser.add_argument("--watch", action="store_true", help="Watch mode: continuously poll memory and update persistence")
    args = parser.parse_args()

    print("================================================================================")
    print("🚀 GROUND SUBCLASS OFFSET DUMPER")
    print("================================================================================")

    pid = get_game_pid()
    if not pid:
        print("[-] Game process not found")
        return

    base_addr = get_game_base_address(pid)
    scanner = MemoryScanner(pid)
    init_dynamic_offsets(scanner, base_addr)

    cgame_ptr = mul.get_cgame_base(scanner, base_addr)
    if not cgame_ptr:
        print("[-] CGame Base not found")
        return

    print(f"[+] Connected to WarThunder PID: {pid} | Base: {hex(base_addr)} | CGame: {hex(cgame_ptr)}")

    while True:
        subclass_off = find_subclass_offset(scanner, cgame_ptr)
        if subclass_off:
            print(f"[+] Found Subclass Enum Offset: {hex(subclass_off)} ({subclass_off} decimal)")
            write_persistence(subclass_off, 0x1F00, confidence=0.95)
        else:
            print("[-] Could not find matching Subclass Offset in active units")

        if not args.watch:
            break

        time.sleep(2.0)


if __name__ == "__main__":
    main()

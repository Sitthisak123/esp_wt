import json
import math
import os
import struct
import sys
import time
from datetime import datetime

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.utils.scanner import MemoryScanner, get_game_pid, get_game_base_address, init_dynamic_offsets
import src.utils.mul as mul

BALLISTIC_PERSISTENCE_PATH = os.path.join(PROJECT_ROOT, "config", "ballistic_layout_persistence.json")
DEFAULT_GAME_BINARY_PATH = "/home/xda-7/MyGames/WarThunder/linux64/aces"

MUZZLE_VELOCITY_OFF = 0x2048
WEAPON_SCAN_START = 0x1000
WEAPON_SCAN_END = 0x3000
WEAPON_SCAN_STEP = 4
PROPS_BASE_SCAN_START = 0x1000
PROPS_BASE_SCAN_END = 0x3000
PROPS_BASE_SCAN_STEP = 4
SEMANTIC_BLOCK_PRE = 0x10
SEMANTIC_BLOCK_POST = 0x40
POST_PROPS_PTR_SCAN_START = 0x2088
POST_PROPS_PTR_SCAN_END = 0x20B8
POST_PROPS_PTR_SCAN_STEP = 8
CHAIN_FOCUS_OFFSETS = (0x20A0, 0x20A8, 0x20B0)
CHAIN_PROBE_BYTES = 0x40
CHAIN_SECOND_LEVEL_PTR_LIMIT = 4

WEAPON_PTR_SCAN_START = 0x300
WEAPON_PTR_SCAN_END = 0x2000
WEAPON_PTR_SCAN_STEP = 8

FIELD_RULES = {
    "speed": {"low": 50.0, "high": 3000.0},
    "mass": {"low": 0.005, "high": 200.0},
    "caliber": {"low": 0.001, "high": 0.5},
    "cx": {"low": 0.01, "high": 3.0},
    "maxDistance": {"low": 100.0, "high": 50000.0},
    "velRange": {"low": 10.0, "high": 4000.0},
}

LAYOUTS = [
    {
        "name": "layout_singleton_2026",
        "speed": 0xB4,
        "mass": 0xAC,
        "caliber": 0xA8,
        "cx": 0xB0,
        "maxDistance": 0xC0,
        "velRange_x": 0xC4,
        "velRange_y": 0xC8,
    },
    {
        "name": "layout_new_guess",
        "speed": 0x00,
        "mass": 0x0C,
        "caliber": 0x10,
        "cx": 0x14,
        "maxDistance": 0x18,
        "velRange_x": 0x24,
        "velRange_y": 0x28,
    },
    {
        "name": "layout_old_guess",
        "speed": -0x08,
        "mass": 0x04,
        "caliber": 0x08,
        "cx": 0x0C,
        "maxDistance": 0x10,
        "velRange_x": 0x24,
        "velRange_y": 0x28,
    },
]

GHIDRA_SEMANTIC_LAYOUT = {
    "ballistics_model_enum": -0x08,
    "mass": 0x04,
    "caliber": 0x08,
    "cx": 0x0C,
    "maxDistance": 0x10,
    "splinterMass_x": 0x1C,
    "splinterMass_y": 0x20,
    "velRange_x": 0x24,
    "velRange_y": 0x28,
}


def layout_to_absolute_offsets(best_layout):
    if not best_layout:
        return None

    layout_name = best_layout.get("layout")
    base_off = best_layout.get("base_off")
    if layout_name is None or base_off is None:
        return None

    layout_spec = None
    for item in LAYOUTS:
        if item["name"] == layout_name:
            layout_spec = item
            break
    if layout_spec is None:
        return None

    return {
        "layout_name": layout_name,
        "base_off": base_off,
        "speed_off": base_off + layout_spec["speed"],
        "mass_off": base_off + layout_spec["mass"],
        "caliber_off": base_off + layout_spec["caliber"],
        "cx_off": base_off + layout_spec["cx"],
        "max_distance_off": base_off + layout_spec["maxDistance"],
        "vel_range_x_off": base_off + layout_spec["velRange_x"],
        "vel_range_y_off": base_off + layout_spec["velRange_y"],
    }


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


def write_ballistic_layout_persistence(payload):
    best_layout = payload.get("best_layout") or {}
    if not best_layout:
        return None
    if best_layout.get("score", -999) < 20:
        return None

    offsets = layout_to_absolute_offsets(best_layout)
    if not offsets:
        return None

    doc = {
        "updated_at": datetime.now().isoformat(),
        "pid": payload.get("pid", 0),
        "image_base": payload.get("image_base", 0),
        "weapon_source": payload.get("weapon_source"),
        "build_fingerprint": _get_binary_fingerprint(),
        "updated_by_tool": "ballistic_layout_dumper",
        "confidence": 0.99 if payload.get("weapon_source") == "ballistic_singleton" else 0.92,
        "best_layout_score": best_layout.get("score", -999),
        "singleton_offset": payload.get("weapon_ptr", 0) - payload.get("image_base", 0) if payload.get("weapon_source") == "ballistic_singleton" else 0,
        "layout": offsets,
        "best_layout_snapshot": {
            "speed": best_layout.get("speed"),
            "mass": best_layout.get("mass"),
            "caliber": best_layout.get("caliber"),
            "cx": best_layout.get("cx"),
            "maxDistance": best_layout.get("maxDistance"),
            "velRange_x": best_layout.get("velRange_x"),
            "velRange_y": best_layout.get("velRange_y"),
        },
    }

    with open(BALLISTIC_PERSISTENCE_PATH, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2, ensure_ascii=False)
    return BALLISTIC_PERSISTENCE_PATH


def hex_dump(data, base_offset=0):
    lines = []
    for i in range(0, len(data), 16):
        chunk = data[i:i + 16]
        hex_part = " ".join(f"{b:02X}" for b in chunk)
        ascii_part = "".join(chr(b) if 32 <= b <= 126 else "." for b in chunk)
        lines.append(f"0x{base_offset + i:04X} | {hex_part:<47} | {ascii_part}")
    return "\n".join(lines)


def read_u64(scanner, addr):
    raw = scanner.read_mem(addr, 8)
    if not raw or len(raw) < 8:
        return 0
    return struct.unpack("<Q", raw)[0]


def read_u32(scanner, addr):
    raw = scanner.read_mem(addr, 4)
    if not raw or len(raw) < 4:
        return 0
    return struct.unpack("<I", raw)[0]


def read_f32(scanner, addr):
    raw = scanner.read_mem(addr, 4)
    if not raw or len(raw) < 4:
        return None
    value = struct.unpack("<f", raw)[0]
    if not (value == value):
        return None
    return value


def is_reasonable_float(value, low=None, high=None):
    if value is None:
        return False
    if not (value == value):
        return False
    if low is not None and value < low:
        return False
    if high is not None and value > high:
        return False
    return True


def score_field_value(field_name, value):
    rule = FIELD_RULES[field_name]
    if not is_reasonable_float(value, rule["low"], rule["high"]):
        return -999

    score = 10
    if field_name == "cx":
        if value > 1.5:
            score -= 5
        elif value <= 1.0:
            score += 2
    elif field_name == "caliber":
        if value <= 0.03:
            score += 2
    elif field_name == "speed":
        if value >= 1200.0:
            score += 2
    elif field_name == "maxDistance":
        if value >= 5000.0:
            score += 1
    return score


def score_props(props):
    if not props:
        return -999

    score = 0
    for field in ("speed", "mass", "caliber", "cx", "maxDistance"):
        score += max(score_field_value(field, props.get(field)), -20)

    vel_x = props.get("velRange_x")
    vel_y = props.get("velRange_y")
    if is_reasonable_float(vel_x, FIELD_RULES["velRange"]["low"], FIELD_RULES["velRange"]["high"]):
        score += 3
    if is_reasonable_float(vel_y, FIELD_RULES["velRange"]["low"], FIELD_RULES["velRange"]["high"]) and vel_y >= (vel_x or 0.0):
        score += 3
    else:
        score -= 2

    mass = props.get("mass")
    cx = props.get("cx")
    if is_reasonable_float(mass, 0.0, 1000.0) and is_reasonable_float(cx, 0.0, 1000.0):
        if abs(mass - cx) <= 0.02:
            score -= 6
    return score


def decode_layout(scanner, base_addr, layout):
    props = {"layout": layout["name"], "base_addr": base_addr}
    for field, off in layout.items():
        if field == "name":
            continue
        props[field] = read_f32(scanner, base_addr + off)
    if layout["name"] == "layout_singleton_2026":
        props_ptr = read_u64(scanner, base_addr + mul.OFF_BS_PROPS_PTR)
        if mul.is_valid_ptr(props_ptr):
            scalar_spd = read_f32(scanner, props_ptr + mul.OFF_BP_SPEED)
            if is_reasonable_float(scalar_spd, 50.0, 3000.0):
                props["speed"] = scalar_spd
            s_dist = read_f32(scanner, props_ptr + mul.OFF_BP_MAX_DIST)
            if is_reasonable_float(s_dist, 100.0, 50000.0):
                props["maxDistance"] = s_dist
        if not is_reasonable_float(props.get("speed"), 50.0, 3000.0):
            vx = read_f32(scanner, base_addr + mul.OFF_BS_VEL_VEC) or 0.0
            vy = read_f32(scanner, base_addr + mul.OFF_BS_VEL_VEC + 4) or 0.0
            vz = read_f32(scanner, base_addr + mul.OFF_BS_VEL_VEC + 8) or 0.0
            props["speed"] = math.hypot(vx, vy, vz)
    props["score"] = score_props(props)
    return props


def read_semantic_props(scanner, weapon_ptr, best_layout):
    if not best_layout:
        return {}

    base_off = best_layout.get("base_off")
    if base_off is None:
        return {}

    base_addr = weapon_ptr + base_off
    semantic = {
        "base_off": base_off,
        "base_addr": base_addr,
        "layout": best_layout.get("layout"),
        "ghidra_fields": {},
    }
    for field_name, rel_off in GHIDRA_SEMANTIC_LAYOUT.items():
        semantic["ghidra_fields"][field_name] = {
            "off": base_off + rel_off,
            "addr": base_addr + rel_off,
            "value": read_f32(scanner, base_addr + rel_off),
        }

    raw_start = max(WEAPON_SCAN_START, base_off - SEMANTIC_BLOCK_PRE)
    raw_end = min(WEAPON_SCAN_END, base_off + SEMANTIC_BLOCK_POST)
    raw = scanner.read_mem(weapon_ptr + raw_start, raw_end - raw_start) or b""
    semantic["raw_start_off"] = raw_start
    semantic["raw_end_off"] = raw_end
    semantic["raw_hex"] = hex_dump(raw, raw_start) if raw else ""

    trailing_refs = []
    for off in range(POST_PROPS_PTR_SCAN_START, POST_PROPS_PTR_SCAN_END, POST_PROPS_PTR_SCAN_STEP):
        ptr = read_u64(scanner, weapon_ptr + off)
        lo_u32 = read_u32(scanner, weapon_ptr + off)
        hi_u32 = read_u32(scanner, weapon_ptr + off + 4)
        item = {
            "off": off,
            "addr": weapon_ptr + off,
            "u64": ptr,
            "lo_u32": lo_u32,
            "hi_u32": hi_u32,
            "is_ptr": bool(mul.is_valid_ptr(ptr)),
        }
        if item["is_ptr"]:
            probe = scanner.read_mem(ptr, 0x20) or b""
            item["ptr_hex"] = hex_dump(probe, 0) if probe else ""
        trailing_refs.append(item)
    semantic["trailing_refs"] = trailing_refs
    semantic["focus_chains"] = read_focus_chains(scanner, weapon_ptr)
    return semantic


def read_focus_chains(scanner, weapon_ptr):
    chains = []
    for off in CHAIN_FOCUS_OFFSETS:
        root_ptr = read_u64(scanner, weapon_ptr + off)
        chain = {
            "weapon_off": off,
            "weapon_addr": weapon_ptr + off,
            "root_ptr": root_ptr,
            "root_valid": bool(mul.is_valid_ptr(root_ptr)),
        }
        if not chain["root_valid"]:
            chains.append(chain)
            continue

        root_raw = scanner.read_mem(root_ptr, CHAIN_PROBE_BYTES) or b""
        chain["root_hex"] = hex_dump(root_raw, 0) if root_raw else ""
        children = []
        for idx in range(CHAIN_SECOND_LEVEL_PTR_LIMIT):
            child_off = idx * 8
            child_ptr = read_u64(scanner, root_ptr + child_off)
            child = {
                "off": child_off,
                "ptr": child_ptr,
                "valid": bool(mul.is_valid_ptr(child_ptr)),
            }
            if child["valid"]:
                child_raw = scanner.read_mem(child_ptr, 0x20) or b""
                child["hex"] = hex_dump(child_raw, 0) if child_raw else ""
            children.append(child)
        chain["children"] = children
        chains.append(chain)
    return chains


def read_weapon_window(scanner, weapon_ptr):
    is_singleton = (getattr(mul, "DAT_BALLISTIC", 0) == weapon_ptr) or (weapon_ptr < 0x20000000)
    start_off = 0x00 if is_singleton else WEAPON_SCAN_START
    end_off = 0x200 if is_singleton else WEAPON_SCAN_END
    raw = scanner.read_mem(weapon_ptr + start_off, end_off - start_off) or b""
    values = []
    for off in range(start_off, end_off, WEAPON_SCAN_STEP):
        value = read_f32(scanner, weapon_ptr + off)
        values.append({
            "off": off,
            "addr": weapon_ptr + off,
            "value": value,
        })
    return raw, values


def collect_field_candidates(window_values):
    candidates = {}
    for field in ("speed", "mass", "caliber", "cx", "maxDistance"):
        entries = []
        for item in window_values:
            score = score_field_value(field, item["value"])
            if score < 0:
                continue
            entries.append({
                "off": item["off"],
                "addr": item["addr"],
                "value": item["value"],
                "score": score,
            })
        entries.sort(key=lambda e: (-e["score"], e["off"]))
        candidates[field] = entries[:12]

    vel_entries = []
    for lo in window_values:
        if not is_reasonable_float(lo["value"], FIELD_RULES["velRange"]["low"], FIELD_RULES["velRange"]["high"]):
            continue
        for hi in window_values:
            if hi["off"] <= lo["off"]:
                continue
            if not is_reasonable_float(hi["value"], FIELD_RULES["velRange"]["low"], FIELD_RULES["velRange"]["high"]):
                continue
            if hi["value"] < lo["value"]:
                continue
            pair_score = 10 - min((hi["off"] - lo["off"]) // 4, 6)
            vel_entries.append({
                "lo_off": lo["off"],
                "lo_addr": lo["addr"],
                "lo_value": lo["value"],
                "hi_off": hi["off"],
                "hi_addr": hi["addr"],
                "hi_value": hi["value"],
                "score": pair_score,
            })
    vel_entries.sort(key=lambda e: (-e["score"], e["lo_off"], e["hi_off"]))
    candidates["velRange"] = vel_entries[:16]
    return candidates


def collect_adjacent_point2_candidates(window_values):
    by_off = {item["off"]: item for item in window_values}
    pairs = []
    for off in sorted(by_off.keys()):
        nxt = off + 4
        if nxt not in by_off:
            continue
        x_val = by_off[off]["value"]
        y_val = by_off[nxt]["value"]
        if not is_reasonable_float(x_val, -100000.0, 100000.0):
            continue
        if not is_reasonable_float(y_val, -100000.0, 100000.0):
            continue
        score = 0
        if is_reasonable_float(x_val, FIELD_RULES["velRange"]["low"], FIELD_RULES["velRange"]["high"]):
            score += 3
        if is_reasonable_float(y_val, FIELD_RULES["velRange"]["low"], FIELD_RULES["velRange"]["high"]) and y_val >= x_val:
            score += 3
        if is_reasonable_float(x_val, 0.0, 1000.0) and is_reasonable_float(y_val, 0.0, 1000.0):
            score += 1
        pairs.append({
            "x_off": off,
            "x_addr": by_off[off]["addr"],
            "x_value": x_val,
            "y_off": nxt,
            "y_addr": by_off[nxt]["addr"],
            "y_value": y_val,
            "score": score,
        })
    pairs.sort(key=lambda e: (-e["score"], e["x_off"]))
    return pairs


def collect_layout_candidates(scanner, weapon_ptr):
    candidates = []
    scan_ranges = [
        (0x00, 0x100, 4),
        (PROPS_BASE_SCAN_START, PROPS_BASE_SCAN_END, PROPS_BASE_SCAN_STEP),
    ]
    for start, end, step in scan_ranges:
        for base_off in range(start, end, step):
            base_addr = weapon_ptr + base_off
            for layout in LAYOUTS:
                props = decode_layout(scanner, base_addr, layout)
                props["base_off"] = base_off
                candidates.append(props)
    candidates.sort(key=lambda c: (-c["score"], c["base_off"], c["layout"]))
    return candidates[:16]


def is_plausible_weapon_block(scanner, weapon_ptr):
    if not mul.is_valid_ptr(weapon_ptr):
        return False, {"reason": "invalid_ptr"}

    raw, window_values = read_weapon_window(scanner, weapon_ptr)
    nonzero = sum(1 for b in raw if b != 0)
    layouts = collect_layout_candidates(scanner, weapon_ptr)
    best_layout = layouts[0] if layouts else None
    
    # We no longer strictly read muzzle velocity from a hardcoded offset,
    # as the offset shifts frequently between updates.
    muzzle_velocity = read_f32(scanner, weapon_ptr + MUZZLE_VELOCITY_OFF)

    ok = False
    if is_reasonable_float(muzzle_velocity, 50.0, 3000.0):
        ok = True
    if best_layout and best_layout["score"] >= 20:
        ok = True
    if nonzero >= 12 and best_layout and best_layout["score"] >= 10:
        ok = True

    return ok, {
        "muzzle_velocity": muzzle_velocity if is_reasonable_float(muzzle_velocity, 50.0, 3000.0) else 0.0,
        "nonzero_bytes": nonzero,
        "best_layout_score": best_layout["score"] if best_layout else -999,
        "best_layout": best_layout,
    }


def scan_weapon_ptr_candidates(scanner, base_ptr):
    candidates = []
    if not mul.is_valid_ptr(base_ptr):
        return candidates

    seen = set()
    for off in range(WEAPON_PTR_SCAN_START, WEAPON_PTR_SCAN_END, WEAPON_PTR_SCAN_STEP):
        ptr = read_u64(scanner, base_ptr + off)
        if not mul.is_valid_ptr(ptr) or ptr in seen:
            continue
        seen.add(ptr)
        ok, meta = is_plausible_weapon_block(scanner, ptr)
        if not ok:
            continue
        candidates.append({
            "source_off": off,
            "weapon_ptr": ptr,
            "meta": meta,
        })

    candidates.sort(
        key=lambda item: (
            -(item["meta"].get("best_layout_score") or -999),
            -int(is_reasonable_float(item["meta"].get("muzzle_velocity"), 50.0, 3000.0)),
            -(item["meta"].get("nonzero_bytes") or 0),
            item["source_off"],
        )
    )
    return candidates


def try_get_active_weapon(scanner, base_addr):
    unit_ptr, _ = mul.get_local_team(scanner, base_addr)
    if not mul.is_valid_ptr(unit_ptr):
        return 0, 0, "controlled_unit_invalid", []

    scan_notes = []

    # 0. Ballistic Singleton (2026+ Architecture)
    singleton_addr = getattr(mul, "DAT_BALLISTIC", 0) or (base_addr + getattr(mul, "BALLISTIC_OFFSET", 0xACA2100))
    if mul.is_valid_ptr(singleton_addr):
        ok, meta = is_plausible_weapon_block(scanner, singleton_addr)
        scan_notes.append({"source": "ballistic_singleton", "weapon_ptr": singleton_addr, "ok": ok, "meta": meta})
        if ok:
            return unit_ptr, singleton_addr, "ballistic_singleton", scan_notes

    weapon_ptr = read_u64(scanner, unit_ptr + mul.OFF_WEAPON_PTR)
    ok, meta = is_plausible_weapon_block(scanner, weapon_ptr)
    scan_notes.append({"source": "unit+OFF_WEAPON_PTR", "weapon_ptr": weapon_ptr, "ok": ok, "meta": meta})
    if ok:
        return unit_ptr, weapon_ptr, "unit+OFF_WEAPON_PTR", scan_notes

    cgame_ptr = mul.get_cgame_base(scanner, base_addr)
    if not mul.is_valid_ptr(cgame_ptr):
        return unit_ptr, 0, "cgame_invalid", scan_notes

    weapon_ptr = read_u64(scanner, cgame_ptr + mul.OFF_WEAPON_PTR)
    ok, meta = is_plausible_weapon_block(scanner, weapon_ptr)
    scan_notes.append({"source": "cgame+OFF_WEAPON_PTR", "weapon_ptr": weapon_ptr, "ok": ok, "meta": meta})
    if ok:
        return unit_ptr, weapon_ptr, "cgame+OFF_WEAPON_PTR", scan_notes

    unit_candidates = scan_weapon_ptr_candidates(scanner, unit_ptr)
    scan_notes.append({"source": "unit_scan", "count": len(unit_candidates)})
    if unit_candidates:
        best = unit_candidates[0]
        return unit_ptr, best["weapon_ptr"], f"unit_scan+{hex(best['source_off'])}", scan_notes

    cgame_candidates = scan_weapon_ptr_candidates(scanner, cgame_ptr)
    scan_notes.append({"source": "cgame_scan", "count": len(cgame_candidates)})
    if cgame_candidates:
        best = cgame_candidates[0]
        return unit_ptr, best["weapon_ptr"], f"cgame_scan+{hex(best['source_off'])}", scan_notes

    return unit_ptr, 0, "weapon_not_found", scan_notes


def dump_weapon_block(scanner, weapon_ptr):
    weapon_raw, window_values = read_weapon_window(scanner, weapon_ptr)
    field_candidates = collect_field_candidates(window_values)
    layout_candidates = collect_layout_candidates(scanner, weapon_ptr)
    best_layout = layout_candidates[0] if layout_candidates else None
    semantic_props = read_semantic_props(scanner, weapon_ptr, best_layout)
    point2_candidates = collect_adjacent_point2_candidates(window_values)

    return {
        "weapon_ptr": weapon_ptr,
        "muzzle_velocity_addr": weapon_ptr + MUZZLE_VELOCITY_OFF,
        "muzzle_velocity": read_f32(scanner, weapon_ptr + MUZZLE_VELOCITY_OFF),
        "weapon_window_hex": hex_dump(weapon_raw, WEAPON_SCAN_START) if weapon_raw else "",
        "window_values": window_values,
        "field_candidates": field_candidates,
        "layout_candidates": layout_candidates,
        "best_layout": best_layout,
        "semantic_props": semantic_props,
        "point2_candidates": point2_candidates,
    }


def write_dump_files(payload):
    os.makedirs("dumps", exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    json_path = os.path.join("dumps", f"origin_dragoff_dump_{stamp}.json")
    txt_path = os.path.join("dumps", f"origin_dragoff_dump_{stamp}.txt")

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)

    lines = [
        "ORIGIN DRAGOFF DUMPER",
        "=" * 80,
        f"PID: {payload['pid']}",
        f"Image Base: {hex(payload['image_base'])}",
        f"Controlled Unit: {hex(payload['unit_ptr']) if payload['unit_ptr'] else '0x0'}",
        f"Weapon Source: {payload['weapon_source']}",
        f"Weapon Ptr: {hex(payload['weapon_ptr']) if payload['weapon_ptr'] else '0x0'}",
        "",
    ]

    if payload.get("scan_notes"):
        lines.append("WEAPON POINTER PROBE")
        for item in payload["scan_notes"]:
            if "weapon_ptr" in item:
                lines.append(
                    f"  {item['source']}: ptr={hex(item['weapon_ptr']) if item['weapon_ptr'] else '0x0'} "
                    f"ok={item.get('ok')} meta={item.get('meta')}"
                )
            else:
                lines.append(f"  {item['source']}: count={item.get('count', 0)}")
        lines.append("")

    if payload.get("weapon_ptr"):
        lines.extend(
            [
                f"Muzzle Velocity @ {hex(payload['muzzle_velocity_addr'])}: {payload['muzzle_velocity']}",
                "",
                "BEST LAYOUT",
                json.dumps(payload.get("best_layout"), indent=2, ensure_ascii=False),
                "",
                "GHIDRA SEMANTIC FIELDS",
            ]
        )
        for field_name, item in (payload.get("semantic_props", {}).get("ghidra_fields", {}) or {}).items():
            lines.append(
                f"  {field_name}: off={hex(item['off'])} addr={hex(item['addr'])} value={item['value']}"
            )
        lines.extend(
            [
                "",
                "POST PROPS REFS",
            ]
        )
        for item in payload.get("semantic_props", {}).get("trailing_refs", [])[:16]:
            line = (
                f"  off={hex(item['off'])} addr={hex(item['addr'])} "
                f"u64={hex(item['u64']) if item['u64'] else '0x0'} "
                f"u32=({item['lo_u32']}, {item['hi_u32']}) ptr={item['is_ptr']}"
            )
            lines.append(line)
            if item.get("ptr_hex"):
                lines.append(item["ptr_hex"])
        lines.extend(
            [
                "",
                "FOCUS CHAINS",
            ]
        )
        for chain in payload.get("semantic_props", {}).get("focus_chains", [])[:8]:
            lines.append(
                f"  weapon_off={hex(chain['weapon_off'])} root_ptr={hex(chain['root_ptr']) if chain.get('root_ptr') else '0x0'} "
                f"valid={chain.get('root_valid')}"
            )
            if chain.get("root_hex"):
                lines.append(chain["root_hex"])
            for child in chain.get("children", []):
                lines.append(
                    f"    child_off={hex(child['off'])} ptr={hex(child['ptr']) if child.get('ptr') else '0x0'} valid={child.get('valid')}"
                )
                if child.get("hex"):
                    lines.append(child["hex"])
        lines.extend(
            [
                "",
                "POINT2 CANDIDATES",
            ]
        )
        for item in payload.get("point2_candidates", [])[:16]:
            lines.append(
                f"  x={hex(item['x_off'])}:{item['x_value']} "
                f"y={hex(item['y_off'])}:{item['y_value']} score={item['score']}"
            )
        lines.extend(
            [
                "",
                "FIELD CANDIDATES",
            ]
        )
        for field in ("speed", "mass", "caliber", "cx", "maxDistance"):
            lines.append(f"  [{field}]")
            for item in payload["field_candidates"].get(field, [])[:8]:
                lines.append(
                    f"    off={hex(item['off'])} addr={hex(item['addr'])} "
                    f"value={item['value']} score={item['score']}"
                )
        lines.append("  [velRange]")
        for item in payload["field_candidates"].get("velRange", [])[:8]:
            lines.append(
                f"    lo={hex(item['lo_off'])}:{item['lo_value']} "
                f"hi={hex(item['hi_off'])}:{item['hi_value']} score={item['score']}"
            )

        lines.extend(
            [
                "",
                "TOP LAYOUT CANDIDATES",
            ]
        )
        for idx, cand in enumerate(payload.get("layout_candidates", [])[:8], 1):
            lines.append(
                f"[{idx}] base_off={hex(cand['base_off'])} layout={cand['layout']} score={cand['score']} "
                f"speed={cand.get('speed')} mass={cand.get('mass')} caliber={cand.get('caliber')} "
                f"cx={cand.get('cx')} maxDistance={cand.get('maxDistance')} "
                f"velRange=({cand.get('velRange_x')}, {cand.get('velRange_y')})"
            )

        lines.extend(
            [
                "",
                f"SEMANTIC RAW HEX [weapon + {hex(payload.get('semantic_props', {}).get('raw_start_off', 0))}, "
                f"to {hex(payload.get('semantic_props', {}).get('raw_end_off', 0))}]",
                payload.get("semantic_props", {}).get("raw_hex", ""),
                "",
                f"WEAPON WINDOW HEX [weapon + {hex(WEAPON_SCAN_START)}, size {hex(WEAPON_SCAN_END - WEAPON_SCAN_START)}]",
                payload["weapon_window_hex"],
            ]
        )

    with open(txt_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    return json_path, txt_path


def _round_sig(value, digits=4):
    if value is None:
        return None
    return round(float(value), digits)


def build_profile_signature(payload):
    best = payload.get("best_layout") or {}
    return {
        "weapon_ptr": payload.get("weapon_ptr", 0),
        "speed": _round_sig(best.get("speed"), 2),
        "mass": _round_sig(best.get("mass"), 3),
        "caliber": _round_sig(best.get("caliber"), 4),
        "cx": _round_sig(best.get("cx"), 3),
        "maxDistance": _round_sig(best.get("maxDistance"), 1),
        "velRange_x": _round_sig(best.get("velRange_x"), 1),
        "velRange_y": _round_sig(best.get("velRange_y"), 1),
        "layout": best.get("layout"),
        "base_off": best.get("base_off"),
    }


def signatures_differ(old_sig, new_sig):
    if not old_sig:
        return True
    for key in ("weapon_ptr", "speed", "mass", "caliber", "cx", "maxDistance", "velRange_x", "velRange_y", "layout", "base_off"):
        if old_sig.get(key) != new_sig.get(key):
            return True
    return False


def diff_weapon_window(prev_payload, curr_payload):
    prev_values = {item["off"]: item["value"] for item in prev_payload.get("window_values", [])}
    curr_values = {item["off"]: item["value"] for item in curr_payload.get("window_values", [])}
    diffs = []
    for off in sorted(set(prev_values.keys()) | set(curr_values.keys())):
        old = prev_values.get(off)
        new = curr_values.get(off)
        if old is None or new is None:
            continue
        if abs(float(new) - float(old)) < 1e-6:
            continue
        diffs.append({
            "off": off,
            "old": old,
            "new": new,
            "delta": new - old,
        })
    diffs.sort(key=lambda item: abs(item["delta"]), reverse=True)
    return diffs


def write_watch_session_files(session):
    os.makedirs("dumps", exist_ok=True)
    stamp = session["stamp"]
    json_path = os.path.join("dumps", f"origin_dragoff_watch_{stamp}.json")
    txt_path = os.path.join("dumps", f"origin_dragoff_watch_{stamp}.txt")

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(session, f, indent=2, ensure_ascii=False)

    lines = [
        "ORIGIN DRAGOFF WATCH",
        "=" * 80,
        f"PID: {session['pid']}",
        f"Image Base: {hex(session['image_base'])}",
        f"Start: {session['started_at']}",
        f"Snapshots: {len(session['snapshots'])}",
        "",
    ]

    point2_stats = session.get("point2_stats", {})
    if point2_stats:
        lines.append("POINT2 CHANGE SUMMARY")
        ranked = sorted(
            point2_stats.items(),
            key=lambda item: (-item[1].get("changes", 0), item[0]),
        )
        for key, stat in ranked[:20]:
            lines.append(
                f"  pair={key} changes={stat.get('changes', 0)} "
                f"unique={len(stat.get('unique', []))} last={stat.get('last')}"
            )
        lines.append("")

    focus_chain_stats = session.get("focus_chain_stats", {})
    if focus_chain_stats:
        lines.append("FOCUS CHAIN SUMMARY")
        ranked = sorted(
            focus_chain_stats.items(),
            key=lambda item: (-item[1].get("changes", 0), item[0]),
        )
        for key, stat in ranked[:20]:
            lines.append(
                f"  chain={key} changes={stat.get('changes', 0)} "
                f"unique={len(stat.get('unique', []))} last={stat.get('last')}"
            )
        lines.append("")

    for idx, snap in enumerate(session["snapshots"], 1):
        sig = snap.get("signature", {})
        lines.append(
            f"[{idx}] t={snap['timestamp']} weapon={hex(sig.get('weapon_ptr') or 0)} "
            f"speed={sig.get('speed')} mass={sig.get('mass')} cal={sig.get('caliber')} "
            f"cx={sig.get('cx')} maxDist={sig.get('maxDistance')} "
            f"velRange=({sig.get('velRange_x')}, {sig.get('velRange_y')}) "
            f"layout={sig.get('layout')} base_off={hex(sig.get('base_off') or 0)}"
        )
        lines.append(f"    json={snap.get('json_path')}")
        lines.append(f"    txt={snap.get('txt_path')}")
        lines.append(f"    reason={snap.get('reason')}")
        for item in snap.get("window_diff", [])[:16]:
            lines.append(
                f"    diff off={hex(item['off'])} old={item['old']} new={item['new']} delta={item['delta']}"
            )
        lines.append("")

    with open(txt_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    return json_path, txt_path


def capture_payload(scanner, base_addr):
    unit_ptr, weapon_ptr, weapon_source, scan_notes = try_get_active_weapon(scanner, base_addr)
    payload = {
        "pid": getattr(scanner, "pid", 0),
        "image_base": base_addr,
        "unit_ptr": unit_ptr,
        "weapon_ptr": weapon_ptr,
        "weapon_source": weapon_source,
        "scan_notes": scan_notes,
    }
    if mul.is_valid_ptr(weapon_ptr):
        payload.update(dump_weapon_block(scanner, weapon_ptr))
    return payload


def run_watch_mode(scanner, base_addr, poll_interval=0.35):
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    session = {
        "stamp": stamp,
        "pid": getattr(scanner, "pid", 0),
        "image_base": base_addr,
        "started_at": datetime.now().isoformat(),
        "poll_interval": poll_interval,
        "snapshots": [],
        "point2_stats": {},
        "focus_chain_stats": {},
    }

    print("[*] Watch mode active. เปลี่ยน ammo แล้ว dumper จะจับ snapshot ใหม่อัตโนมัติ")
    print("[*] กด Ctrl+C เพื่อหยุดและเขียน session log")

    prev_payload = None
    prev_sig = None
    seen_signatures = set()

    try:
        while True:
            payload = capture_payload(scanner, base_addr)
            if not mul.is_valid_ptr(payload.get("weapon_ptr", 0)):
                time.sleep(poll_interval)
                continue

            sig = build_profile_signature(payload)
            current_pairs = {
                f"{hex(item['x_off'])}/{hex(item['y_off'])}": (
                    _round_sig(item["x_value"], 3),
                    _round_sig(item["y_value"], 3),
                )
                for item in payload.get("point2_candidates", [])
            }
            previous_pairs = {}
            if prev_payload:
                previous_pairs = {
                    f"{hex(item['x_off'])}/{hex(item['y_off'])}": (
                        _round_sig(item["x_value"], 3),
                        _round_sig(item["y_value"], 3),
                    )
                    for item in prev_payload.get("point2_candidates", [])
                }
            for key, pair in current_pairs.items():
                stat = session["point2_stats"].setdefault(key, {"changes": 0, "unique": [], "last": None})
                if pair not in stat["unique"]:
                    stat["unique"].append(pair)
                if previous_pairs.get(key) != pair:
                    stat["changes"] += 1
                stat["last"] = pair

            current_chains = {}
            for chain in payload.get("semantic_props", {}).get("focus_chains", []):
                child_ptrs = tuple(
                    hex(child.get("ptr") or 0)
                    for child in chain.get("children", [])
                )
                chain_sig = (
                    hex(chain.get("root_ptr") or 0),
                    child_ptrs,
                )
                key = hex(chain.get("weapon_off") or 0)
                current_chains[key] = chain_sig
            previous_chains = {}
            if prev_payload:
                for chain in prev_payload.get("semantic_props", {}).get("focus_chains", []):
                    child_ptrs = tuple(
                        hex(child.get("ptr") or 0)
                        for child in chain.get("children", [])
                    )
                    key = hex(chain.get("weapon_off") or 0)
                    previous_chains[key] = (hex(chain.get("root_ptr") or 0), child_ptrs)
            for key, sig2 in current_chains.items():
                stat = session["focus_chain_stats"].setdefault(key, {"changes": 0, "unique": [], "last": None})
                if sig2 not in stat["unique"]:
                    stat["unique"].append(sig2)
                if previous_chains.get(key) != sig2:
                    stat["changes"] += 1
                stat["last"] = sig2
            sig_key = json.dumps(sig, sort_keys=True, ensure_ascii=False)
            if signatures_differ(prev_sig, sig) and sig_key not in seen_signatures:
                payload["signature"] = sig
                json_path, txt_path = write_dump_files(payload)
                persistence_path = write_ballistic_layout_persistence(payload)
                window_diff = diff_weapon_window(prev_payload or {}, payload)
                reason = "initial_capture" if prev_sig is None else "ballistic_profile_changed"
                session["snapshots"].append({
                    "timestamp": datetime.now().isoformat(),
                    "signature": sig,
                    "json_path": json_path,
                    "txt_path": txt_path,
                    "persistence_path": persistence_path,
                    "reason": reason,
                    "window_diff": window_diff,
                })
                seen_signatures.add(sig_key)
                print(
                    f"[+] Snapshot #{len(session['snapshots'])}: "
                    f"speed={sig.get('speed')} mass={sig.get('mass')} cal={sig.get('caliber')} "
                    f"cx={sig.get('cx')} velRange=({sig.get('velRange_x')}, {sig.get('velRange_y')})"
                )
                if window_diff:
                    top = window_diff[0]
                    print(f"    top diff: off={hex(top['off'])} {top['old']} -> {top['new']}")
                if persistence_path:
                    print(f"    persistence: {persistence_path}")

            prev_payload = payload
            prev_sig = sig
            time.sleep(poll_interval)
    except KeyboardInterrupt:
        print("\n[*] Watch stopped by user.")
    finally:
        json_path, txt_path = write_watch_session_files(session)
        print(f"[+] WATCH JSON: {json_path}")
        print(f"[+] WATCH TEXT: {txt_path}")


def main():
    print("=" * 80)
    print("ORIGIN DRAGOFF DUMPER")
    print("=" * 80)
    print("Usage:")
    print("  sudo venv/bin/python tools/ballistic_layout_dumper.py")
    print("  sudo venv/bin/python tools/ballistic_layout_dumper.py --watch")
    print("-" * 80)

    scanner = None
    try:
        pid = get_game_pid()
        base_addr = get_game_base_address(pid)
        scanner = MemoryScanner(pid)
        init_dynamic_offsets(scanner, base_addr)
        watch_mode = ("--watch" in sys.argv) or ("-w" in sys.argv)
        if watch_mode:
            run_watch_mode(scanner, base_addr)
            return

        payload = capture_payload(scanner, base_addr)
        unit_ptr = payload["unit_ptr"]
        weapon_ptr = payload["weapon_ptr"]
        weapon_source = payload["weapon_source"]

        print(f"[*] PID: {pid}")
        print(f"[*] Image Base: {hex(base_addr)}")
        print(f"[*] Controlled Unit: {hex(unit_ptr) if unit_ptr else '0x0'}")

        if not mul.is_valid_ptr(weapon_ptr):
            print(f"[-] Active weapon pointer not found ({weapon_source})")
            payload["error"] = weapon_source
            json_path, txt_path = write_dump_files(payload)
            print(f"[+] JSON: {json_path}")
            print(f"[+] TEXT: {txt_path}")
            return

        best_layout = payload.get("best_layout") or {}
        print(f"[*] Weapon Ptr: {hex(weapon_ptr)} ({weapon_source})")
        print(f"[*] Muzzle Velocity @ {hex(payload['muzzle_velocity_addr'])}: {payload['muzzle_velocity']}")
        if best_layout:
            print(
                f"[*] Best Layout: base_off={hex(best_layout.get('base_off', 0))} "
                f"layout={best_layout.get('layout')} score={best_layout.get('score')}"
            )
            print(
                f"    speed={best_layout.get('speed')} mass={best_layout.get('mass')} "
                f"caliber={best_layout.get('caliber')} cx={best_layout.get('cx')} "
                f"maxDistance={best_layout.get('maxDistance')} "
                f"velRange=({best_layout.get('velRange_x')}, {best_layout.get('velRange_y')})"
            )
        else:
            print("[*] Best Layout: none")

        for field in ("speed", "mass", "caliber", "cx", "maxDistance"):
            candidates = payload["field_candidates"].get(field, [])
            if candidates:
                top = candidates[0]
                print(f"[*] Top {field}: off={hex(top['off'])} value={top['value']} score={top['score']}")
        semantic_fields = payload.get("semantic_props", {}).get("ghidra_fields", {})
        if semantic_fields:
            print("[*] Ghidra semantic fields:")
            for name in ("mass", "caliber", "cx", "maxDistance", "splinterMass_x", "splinterMass_y", "velRange_x", "velRange_y"):
                item = semantic_fields.get(name)
                if item:
                    print(f"    {name}: off={hex(item['off'])} value={item['value']}")
        trailing_refs = payload.get("semantic_props", {}).get("trailing_refs", [])
        valid_refs = [item for item in trailing_refs if item.get("is_ptr")]
        if valid_refs:
            print("[*] Post-props pointer refs:")
            for item in valid_refs[:6]:
                print(f"    off={hex(item['off'])} ptr={hex(item['u64'])}")
        focus_chains = payload.get("semantic_props", {}).get("focus_chains", [])
        if focus_chains:
            print("[*] Focus chains:")
            for chain in focus_chains:
                if not chain.get("root_valid"):
                    continue
                child_ptrs = ", ".join(
                    hex(child.get("ptr") or 0)
                    for child in chain.get("children", [])
                    if child.get("valid")
                )
                print(
                    f"    off={hex(chain['weapon_off'])} root={hex(chain['root_ptr'])} "
                    f"children=[{child_ptrs}]"
                )
        vel_candidates = payload["field_candidates"].get("velRange", [])
        if vel_candidates:
            top = vel_candidates[0]
            print(
                f"[*] Top velRange: lo={hex(top['lo_off'])}:{top['lo_value']} "
                f"hi={hex(top['hi_off'])}:{top['hi_value']} score={top['score']}"
            )
        point2_candidates = payload.get("point2_candidates", [])
        if point2_candidates:
            top = point2_candidates[0]
            print(
                f"[*] Top Point2 pair: x={hex(top['x_off'])}:{top['x_value']} "
                f"y={hex(top['y_off'])}:{top['y_value']} score={top['score']}"
            )

        json_path, txt_path = write_dump_files(payload)
        persistence_path = write_ballistic_layout_persistence(payload)
        print("-" * 80)
        print(f"[+] JSON: {json_path}")
        print(f"[+] TEXT: {txt_path}")
        if persistence_path:
            print(f"[+] PERSISTENCE: {persistence_path}")

    except Exception as e:
        print(f"[-] Critical error: {e}")
    finally:
        if scanner:
            try:
                scanner.close()
            except Exception:
                pass


if __name__ == "__main__":
    main()

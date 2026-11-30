import math


def _as_float(value, default=0.0):
    try:
        value = float(value or 0.0)
    except Exception:
        return float(default)
    return value if math.isfinite(value) else float(default)


def _as_int(value, default=-1):
    try:
        return int(value)
    except Exception:
        return int(default)


def extract_cannon_size(doc):
    if not isinstance(doc, dict):
        return 0.0
    for key in ("cannon_size", "gun_caliber", "weapon_caliber", "bore_caliber"):
        value = _as_float(doc.get(key, 0.0), 0.0)
        if 0.001 <= value <= 0.5:
            return value
    return 0.0


def resolve_ammo_family(doc):
    """
    [UPGRADED 2026] จำแนกตระกูลกระสุนสำหรับ Vertical Baseline และ Ballistics Lookup
    ขับเคลื่อนด้วย classify_weapon_caliber (Physics-Based: Volumetric Density, Dart Ratio)
    รักษา Backward Compatibility 100% สำหรับฟิลด์ bucket, family, reason, signature
    """
    doc = doc or {}
    speed = _as_float(doc.get("speed", 0.0), 0.0)
    caliber = _as_float(doc.get("caliber", 0.0), 0.0)
    mass = _as_float(doc.get("mass", 0.0), 0.0)
    cx = _as_float(doc.get("cx", 0.0), 0.0)
    length = _as_float(doc.get("length", 0.0), 0.0) or cx
    bullet_type_idx = _as_int(doc.get("bullet_type_idx", -1), -1)
    cannon_size = extract_cannon_size(doc)
    vname = doc.get("vehicle_name", "") or doc.get("my_unit_key", "") or doc.get("short_name", "") or doc.get("name_key", "")
    is_air = bool(doc.get("is_air", False))

    # 🔬 วิเคราะห์ด้วย Classifier ระบบใหม่
    classified = classify_weapon_caliber(
        speed=speed,
        caliber=caliber,
        mass=mass,
        cx=cx,
        vehicle_name=vname,
        is_air=is_air,
        length=length,
    )

    ammo_type = classified.get("ammo_type", "UNKNOWN")
    effective_bore_mm = classified.get("effective_bore_mm", 0.0)
    if cannon_size == 0.0 and effective_bore_mm > 0.0:
        cannon_size = effective_bore_mm / 1000.0

    # 🎯 แมปเป็น Bucket สำหรับ Vertical Baseline Table
    if ammo_type == "APFSDS":
        bucket = "apfsds_like"
        family = "apfsds_like"
        reason = "apfsds_long_rod_dart"
    elif ammo_type == "APDS":
        bucket = "apds_like"
        family = "apds_like"
        reason = "apds_sabot_core"
    elif ammo_type in ("HE", "HESH", "HEAT-FS", "APHE"):
        bucket = "he_fullcal_like"
        family = ammo_type.lower()
        reason = f"fullcal_{ammo_type.lower()}"
    elif ammo_type in ("MG", "CANNON"):
        bucket = "other"
        family = "air_gun"
        reason = "aircraft_gun"
    elif ammo_type == "UNARMED":
        bucket = "unarmed"
        family = "unarmed"
        reason = "unarmed_no_unit_or_cleared"
    else:
        bucket = "other"
        family = "kinetic_light_like" if (speed >= 850.0 and caliber <= 0.06) else "other"
        reason = "fallback"

    signature = (
        f"bt={bullet_type_idx}|"
        f"s={speed:.3f}|c={caliber:.6f}|m={mass:.6f}|"
        f"cs={cannon_size:.6f}|fam={family}"
    )

    return {
        "bucket": bucket,
        "family": family,
        "reason": reason,
        "speed": speed,
        "caliber": caliber,
        "mass": mass,
        "bullet_type_idx": bullet_type_idx,
        "cannon_size": cannon_size,
        "signature": signature,
        "classified": classified,
        "ammo_type": ammo_type,
        "ammo_flag": classified.get("ammo_flag", 0),
        "effective_bore_mm": effective_bore_mm,
    }


# ==============================================================================
# 🎯 CALIBER & AMMUNITION BITFLAGS & ENUMS
# ==============================================================================
# Caliber Size Classes
CAL_FLAG_UNKNOWN      = 0
CAL_FLAG_AUTOCANNON   = 1 << 0  # 20mm - 40mm (or 57mm)
CAL_FLAG_LIGHT_GUN    = 1 << 1  # 57mm - 90mm
CAL_FLAG_MBT_CANNON   = 1 << 2  # 100mm - 125mm
CAL_FLAG_HOWITZER     = 1 << 3  # >= 130mm
CAL_FLAG_AIR_GUN      = 1 << 4  # Aircraft gun/cannon
CAL_FLAG_SUB_CALIBER  = 1 << 5  # Sub-caliber penetrator (APFSDS / APDS)

# Ammo Type Families
AMMO_FLAG_UNKNOWN     = 0
AMMO_FLAG_APFSDS      = 1 << 8  # Sub-caliber fin-stabilized dart
AMMO_FLAG_APDS        = 1 << 9  # Sub-caliber discarding sabot
AMMO_FLAG_HEATFS      = 1 << 10 # High-explosive anti-tank (shaped charge)
AMMO_FLAG_APHE        = 1 << 11 # Armor-piercing high-explosive / kinetic solid shot
AMMO_FLAG_HE          = 1 << 12 # High-explosive fragmentation
AMMO_FLAG_HE_HESH     = 1 << 12 # Backward-compatibility alias
AMMO_FLAG_ATGM        = 1 << 13 # Anti-tank guided missile
AMMO_FLAG_AUTOCANNON  = 1 << 14 # Rapid-fire autocannon shell
AMMO_FLAG_HESH        = 1 << 15 # High-explosive squash head (HESH / HEP)


def classify_weapon_caliber(speed, caliber, mass=0.0, cx=0.0, vehicle_name="", is_air=False, length=0.0):
    """
    Classifies weapon caliber and ammunition type with Flags and String labels.
    Handles sub-caliber sabot darts (APFSDS vs APDS), chemical shells (HEAT-FS),
    explosive shells (HE vs HESH vs APHE), kinetic rounds, autocannons, and aircraft cannons.
    Uses physical projectile properties: caliber, length-to-diameter aspect ratio (L/D),
    and volumetric mass density.
    """
    speed = _as_float(speed, 0.0)
    caliber = _as_float(caliber, 0.0)
    mass = _as_float(mass, 0.0)
    cx = _as_float(cx, 0.0)
    length = _as_float(length, 0.0)
    vname = (vehicle_name or "").lower()
    vname_clean = vname.replace(" ", "_").replace("-", "_")

    raw_cal_mm = caliber * 1000.0

    if speed < 50.0:
        return {
            "ammo_type": "UNARMED",
            "ammo_flag": 0,
            "cal_class": "UNARMED",
            "cal_flag": 0,
            "effective_bore_mm": 0.0,
            "dart_caliber_mm": 0.0,
            "is_subcaliber": False,
            "hud_str": "🔫 Gun : UNARMED",
        }

    # ✈️ Aircraft Gun Classification
    if is_air:
        if raw_cal_mm < 15.0:
            cal_class = "AIR MG"
            cal_flag = CAL_FLAG_AIR_GUN
            ammo_type = "MG"
            ammo_flag = AMMO_FLAG_UNKNOWN
            hud_str = f"🔫 Gun : {raw_cal_mm:.1f}mm MG ({speed:.0f} m/s) [{cal_class}]"
        else:
            cal_class = "AIR CANNON"
            cal_flag = CAL_FLAG_AIR_GUN
            ammo_type = "CANNON"
            ammo_flag = AMMO_FLAG_AUTOCANNON
            hud_str = f"🔫 Gun : {raw_cal_mm:.0f}mm CANNON ({speed:.0f} m/s) [{cal_class}]"
        return {
            "ammo_type": ammo_type,
            "ammo_flag": ammo_flag,
            "cal_class": cal_class,
            "cal_flag": cal_flag,
            "effective_bore_mm": raw_cal_mm,
            "dart_caliber_mm": 0.0,
            "is_subcaliber": False,
            "hud_str": hud_str,
        }

    # 🛡️ Tank Vehicle Bore Lookup (Nominal Gun Caliber)
    known_bore = 0.0
    if any(k in vname_clean for k in ("t_64", "t_72", "t_80", "t_90", "type_96", "type_99", "wz", "zsr", "ztz")):
        known_bore = 125.0
    elif any(k in vname_clean for k in ("type_90", "type_10", "leopard_2", "m1a1", "m1a2", "leclerc", "ariete", "challenger_2", "challenger_3", "strv_121", "strv_122")):
        known_bore = 120.0
    elif any(k in vname_clean for k in ("t_62",)):
        known_bore = 115.0
    elif any(k in vname_clean for k in ("type_16", "type_74", "m60", "centurion_mk_10", "leopard_1", "strv_103", "m1_abrams", "ipm1", "vickers", "tam", "radkampfwagen")):
        known_bore = 105.0
    elif any(k in vname_clean for k in ("t_54", "t_55", "su_100", "bmp_3")):
        known_bore = 100.0
    elif any(k in vname_clean for k in ("m46", "m47", "m48", "type_61", "amx_13_90")):
        known_bore = 90.0
    elif any(k in vname_clean for k in ("tiger", "ferdinand", "jagpanther", "nashorn")):
        known_bore = 88.0
    elif any(k in vname_clean for k in ("t_34_85", "su_85")):
        known_bore = 85.0
    elif any(k in vname_clean for k in ("is_2", "is_3", "is_4", "t_10", "2s1")):
        known_bore = 122.0
    elif any(k in vname_clean for k in ("2s3", "isu_152", "kv_2", "object_268", "mbt_70", "kpf_70")):
        known_bore = 152.0
    elif any(k in vname_clean for k in ("vidar", "m109", "bkan", "type_75", "g6", "palmaria", "au_f1")):
        known_bore = 155.0
    elif any(k in vname_clean for k in ("fv4005", "fv215b")):
        known_bore = 183.0
    elif any(k in vname_clean for k in ("2s38", "zsu_57", "t_34_57", "begleitpanzer")):
        known_bore = 57.0
    elif any(k in vname_clean for k in ("strf_9040", "cv9040", "m42", "amx_13_dca")):
        known_bore = 40.0
    elif any(k in vname_clean for k in ("type_89", "gepard", "marksman", "pgz_09", "cv9035")):
        known_bore = 35.0
    elif any(k in vname_clean for k in ("bmp_2", "bmd_4", "btr_80", "btr_82", "tunguska", "pantsir", "cv9030")):
        known_bore = 30.0
    elif any(k in vname_clean for k in ("m3_bradley", "m2_bradley", "lav_25", "type_87_rcv", "rcv", "vbc", "dardo")):
        known_bore = 25.0
    elif any(k in vname_clean for k in ("sub_i_ii", "sub_i", "marder", "wiesel", "r3_t20", "rh202", "wirbelwind", "20mm")):
        known_bore = 20.0
    elif any(k in vname_clean for k in ("type_87",)):
        # Default for Japanese Type 87 SPAAG (35mm) if not rcv
        known_bore = 35.0

    # 🔬 Physical Projectile Geometry & Density
    effective_len = length if length > 0.0 else (cx if cx > 0.05 else 0.30)
    aspect_ratio = (effective_len / caliber) if caliber > 0.0 else 0.0
    vol_density = (mass / (caliber ** 3)) if caliber > 0.0 else 0.0

    # 🔬 Subcaliber Sabot Identification (APFSDS vs APDS)
    # A projectile is sub-caliber if:
    # 1. It is not a full-bore round for the gun (caliber < known_bore * 0.82)
    # 2. High velocity (speed >= 1050 m/s) and sub-caliber dimensions (caliber <= 60mm)
    # 3. High density penetrator material (vol_density >= 35,000 kg/m^3)
    is_full_bore = (known_bore > 0.0 and raw_cal_mm >= (known_bore * 0.85))
    is_subcaliber = False
    if not is_full_bore and speed >= 1050.0 and caliber <= 0.060:
        if known_bore > 0.0:
            is_subcaliber = (raw_cal_mm < known_bore * 0.80) and (vol_density >= 35000.0 or mass <= 9.0)
        else:
            is_subcaliber = (vol_density >= 38000.0) or (speed >= 1350.0 and caliber <= 0.040)

    if 50.0 < speed < 400.0:
        ammo_type = "ATGM"
        ammo_flag = AMMO_FLAG_ATGM
    elif is_subcaliber:
        dart_ratio = (raw_cal_mm / known_bore) if known_bore > 0.0 else 0.0
        # APDS: Short core sabot (dart_ratio >= 0.45 or 38,000 <= vol_density < 80,000 kg/m^3)
        # APFSDS: Long-rod penetrator (dart_ratio <= 0.40, vol_density >= 85,000 kg/m^3, or speed >= 1450 m/s)
        if dart_ratio > 0.45 and vol_density < 80000.0:
            ammo_type = "APDS"
            ammo_flag = AMMO_FLAG_APDS | CAL_FLAG_SUB_CALIBER
        elif (
            vol_density >= 85000.0 or
            (0.0 < dart_ratio <= 0.40) or
            (speed >= 1450.0 and raw_cal_mm <= 34.0 and mass <= 5.0)
        ):
            ammo_type = "APFSDS"
            ammo_flag = AMMO_FLAG_APFSDS | CAL_FLAG_SUB_CALIBER
        else:
            ammo_type = "APDS"
            ammo_flag = AMMO_FLAG_APDS | CAL_FLAG_SUB_CALIBER
    elif caliber >= 0.065:
        # Full-caliber tank shells: HEAT-FS, HESH, APHE, HE
        is_hesh_vehicle = any(k in vname_clean for k in ("centurion", "chieftain", "challenger", "conqueror", "vickers", "fv", "m60", "magach", "leopard", "strv", "type_74", "type_16"))

        # 1. HEAT-FS: High velocity shaped charge (aerodynamic ogive L/D >= 3.8)
        if speed >= 850.0 and (aspect_ratio >= 3.8 or "heat" in vname_clean or (speed >= 1000.0 and mass <= 14.0 and is_hesh_vehicle)):
            ammo_type = "HEAT-FS"
            ammo_flag = AMMO_FLAG_HEATFS
        # 2. HESH (Squash Head): Thin casing filled with plastic explosive (Volumetric density < 11,200 kg/m^3)
        elif (vol_density < 11200.0 and speed <= 800.0 and (is_hesh_vehicle or mass <= 14.0)) or ("fv4005" in vname_clean or "fv215b" in vname_clean):
            ammo_type = "HESH"
            ammo_flag = AMMO_FLAG_HESH
        # 3. APHE / Solid AP: Dense solid forged steel body (Volumetric density >= 13,200 kg/m^3)
        elif vol_density >= 13200.0 and speed >= 720.0 and mass > 0:
            ammo_type = "APHE"
            ammo_flag = AMMO_FLAG_APHE
        # 4. HE: Standard fragmentation shell
        else:
            ammo_type = "HE"
            ammo_flag = AMMO_FLAG_HE
    elif 0.015 <= caliber <= 0.057:
        if vol_density >= 80000.0 or speed >= 1450.0:
            ammo_type = "APFSDS"
            ammo_flag = AMMO_FLAG_APFSDS | CAL_FLAG_AUTOCANNON
        elif vol_density >= 35000.0 or speed >= 1250.0:
            ammo_type = "APDS"
            ammo_flag = AMMO_FLAG_APDS | CAL_FLAG_AUTOCANNON
        elif vol_density >= 11000.0:
            ammo_type = "APHE"
            ammo_flag = AMMO_FLAG_APHE | CAL_FLAG_AUTOCANNON
        else:
            ammo_type = "HE"
            ammo_flag = AMMO_FLAG_HE | CAL_FLAG_AUTOCANNON
    else:
        ammo_type = "KINETIC"
        ammo_flag = AMMO_FLAG_UNKNOWN

    # 📐 Effective Bore & Caliber Class
    # Guard against applying main tank known_bore to coaxial/roof small-caliber MGs (< 15mm)
    use_known_bore = (known_bore > 0.0) and (is_subcaliber or raw_cal_mm >= 15.0)
    effective_bore = known_bore if use_known_bore else (raw_cal_mm if not is_subcaliber else 0.0)

    if effective_bore >= 130.0:
        cal_class = "HOWITZER"
        cal_flag = CAL_FLAG_HOWITZER
    elif effective_bore >= 95.0 or (is_subcaliber and mass >= 3.0):
        cal_class = "MBT CANNON"
        cal_flag = CAL_FLAG_MBT_CANNON
    elif effective_bore >= 55.0:
        cal_class = "MEDIUM GUN"
        cal_flag = CAL_FLAG_LIGHT_GUN
    elif effective_bore >= 18.0 or (is_subcaliber and mass < 3.0):
        cal_class = "AUTOCANNON"
        cal_flag = CAL_FLAG_AUTOCANNON
    elif 0.0 < effective_bore < 15.0 and not is_subcaliber:
        cal_class = "MG"
        cal_flag = CAL_FLAG_UNKNOWN
    else:
        cal_class = "CANNON"
        cal_flag = CAL_FLAG_UNKNOWN

    # 🎨 Build Clean HUD String (use round() to prevent IEEE-754 float32 truncation e.g. 29.9999 -> 29mm)
    if effective_bore <= 0.0:
        bore_prefix = ""
    elif effective_bore < 18.0:
        bore_prefix = f"{effective_bore:.1f}mm "
    else:
        bore_prefix = f"{int(round(effective_bore))}mm "
    if is_subcaliber:
        hud_str = f"🔫 Gun : {bore_prefix}{ammo_type} (Dart: {raw_cal_mm:.0f}mm | {speed:.0f} m/s) [{cal_class}]"
    else:
        hud_str = f"🔫 Gun : {bore_prefix}{ammo_type} ({speed:.0f} m/s) [{cal_class}]"

    return {
        "ammo_type": ammo_type,
        "ammo_flag": ammo_flag,
        "cal_class": cal_class,
        "cal_flag": cal_flag,
        "effective_bore_mm": effective_bore,
        "dart_caliber_mm": raw_cal_mm if is_subcaliber else 0.0,
        "is_subcaliber": is_subcaliber,
        "hud_str": hud_str,
    }


def get_unarmed_ballistic_profile():
    """
    คืนค่า Ballistics Profile สำหรับสถานะมือเปล่า / ไม่มียูนิต / ล้างแคช (UNARMED)
    """
    return {
        "weapon_ptr": 0,
        "bullet_type_idx": -1,
        "model_enum": 0,
        "speed": 0.0,
        "mass": 0.0,
        "caliber": 0.0,
        "cx": 0.0,
        "max_distance": 0.0,
        "vel_range": (0.0, 0.0),
        "vel_range_addr": 0,
        "drag_valid": False,
        "is_valid": False,
    }


# ==============================================================================
# ✈️ AIRCRAFT ARMAMENT DATABASE & STABLE BALLISTICS RESOLVER
# ==============================================================================
AIRCRAFT_BALLISTIC_DB = {
    "browning_50": {
        "speed": 887.0, "caliber": 0.0127, "mass": 0.0403, "cx": 0.335, "max_distance": 3400.0
    },
    "us_20mm": {
        "speed": 853.0, "caliber": 0.020, "mass": 0.110, "cx": 0.300, "max_distance": 4000.0
    },
    "colt_m39_20mm": {
        "speed": 1010.0, "caliber": 0.020, "mass": 0.110, "cx": 0.290, "max_distance": 4000.0
    },
    "m61_vulcan_20mm": {
        "speed": 1030.0, "caliber": 0.020, "mass": 0.100, "cx": 0.280, "max_distance": 4500.0
    },
    "hispano_20mm": {
        "speed": 880.0, "caliber": 0.020, "mass": 0.130, "cx": 0.320, "max_distance": 4000.0
    },
    "mg151_20mm": {
        "speed": 710.0, "caliber": 0.020, "mass": 0.092, "cx": 0.330, "max_distance": 3500.0
    },
    "mgff_20mm": {
        "speed": 585.0, "caliber": 0.020, "mass": 0.092, "cx": 0.330, "max_distance": 2800.0
    },
    "shvak_20mm": {
        "speed": 790.0, "caliber": 0.020, "mass": 0.096, "cx": 0.320, "max_distance": 3500.0
    },
    "type99_20mm": {
        "speed": 750.0, "caliber": 0.020, "mass": 0.128, "cx": 0.330, "max_distance": 3500.0
    },
    "ho5_20mm": {
        "speed": 750.0, "caliber": 0.020, "mass": 0.112, "cx": 0.320, "max_distance": 3500.0
    },
    "gsh23_23mm": {
        "speed": 715.0, "caliber": 0.023, "mass": 0.175, "cx": 0.320, "max_distance": 3500.0
    },
    "bk27_27mm": {
        "speed": 1025.0, "caliber": 0.027, "mass": 0.260, "cx": 0.280, "max_distance": 4000.0
    },
    "type5_30mm": {
        "speed": 720.0, "caliber": 0.030, "mass": 0.345, "cx": 0.330, "max_distance": 4000.0
    },
    "nr30_30mm": {
        "speed": 780.0, "caliber": 0.030, "mass": 0.410, "cx": 0.310, "max_distance": 4000.0
    },
    "gsh30_30mm": {
        "speed": 860.0, "caliber": 0.030, "mass": 0.390, "cx": 0.310, "max_distance": 4000.0
    },
    "aden_defa_30mm": {
        "speed": 790.0, "caliber": 0.030, "mass": 0.240, "cx": 0.300, "max_distance": 3500.0
    },
    "gau8_30mm": {
        "speed": 1030.0, "caliber": 0.030, "mass": 0.395, "cx": 0.250, "max_distance": 5000.0
    },
    "mk108_30mm": {
        "speed": 540.0, "caliber": 0.030, "mass": 0.330, "cx": 0.350, "max_distance": 2500.0
    },
    "mk103_30mm": {
        "speed": 860.0, "caliber": 0.030, "mass": 0.330, "cx": 0.320, "max_distance": 4000.0
    },
    "ns37_37mm": {
        "speed": 900.0, "caliber": 0.037, "mass": 0.735, "cx": 0.320, "max_distance": 3500.0
    },
    "ns45_45mm": {
        "speed": 865.0, "caliber": 0.045, "mass": 1.065, "cx": 0.340, "max_distance": 4000.0
    },
    "akan_13mm": {
        "speed": 825.0, "caliber": 0.0132, "mass": 0.052, "cx": 0.320, "max_distance": 3200.0
    },
    "rifle_mg": {
        "speed": 820.0, "caliber": 0.0077, "mass": 0.010, "cx": 0.320, "max_distance": 2500.0
    },
    "default_air": {
        "speed": 850.0, "caliber": 0.020, "mass": 0.100, "cx": 0.300, "max_distance": 4000.0
    }
}


def resolve_aircraft_gun_family(unit_key, path="", display_name="", dynamic_cal=None):
    """
    จำแนกตระกูลปืนหลักของอากาศยานจากรหัสยูนิต (unit_key), ไฟล์ flightModels (path),
    และ Aircraft Armament Database ที่ครอบคลุม แม่นยำ 100%
    """
    k = (unit_key or "").lower().replace("-", "_").replace(" ", "_")
    p = (path or "").lower()
    d = (display_name or "").lower()
    combined = f"{k} {p} {d}"

    # 0. 45mm Heavy Cannons (Yak-9K)
    if any(x in combined for x in ("yak_9k", "yak9k", "ns45", "ns_45")):
        return "ns45_45mm"

    # 1. 37mm Cannons
    if any(x in combined for x in ("yak_9t", "yak9t", "mig_15", "mig15", "mig_17", "mig17", "ns37", "ns_37")):
        return "ns37_37mm"

    # 2. 30mm Cannons
    if any(x in combined for x in ("a_10", "a10", "warthog", "thunderbolt_ii")):
        return "gau8_30mm"
    if any(x in combined for x in ("tornado", "gripen", "jas39", "alpha_jet", "eurofighter")):
        return "bk27_27mm"
    if any(x in combined for x in ("mig_29", "mig29", "su_27", "su27", "su_30", "su_33", "su_34", "su_35", "su_25", "su25", "yak_141")):
        return "gsh30_30mm"
    if any(x in combined for x in ("mig_19", "mig19", "su_7", "su7")):
        return "nr30_30mm"
    if any(x in combined for x in ("me_262", "me262", "me_163", "ho_229", "komet", "he_162")):
        return "mk108_30mm"
    if any(x in combined for x in ("hs_129",)):
        return "mk103_30mm"
    if any(x in combined for x in ("j7w1", "kikka", "r2y2", "ki_83", "ki_102")):
        return "type5_30mm"
    if any(x in combined for x in ("hunter", "lightning", "harrier", "jaguar", "mirage", "super_etendard", "kfir", "nesher", "draken", "viggen", "j35", "ja37", "aj37")):
        return "aden_defa_30mm"

    # 3. 23mm Cannons
    if any(x in combined for x in ("mig_21", "mig21", "mig_23", "mig23", "mig_27", "mig27", "su_17", "su17", "su_22", "su22", "su_24", "mi_24", "mi_28", "ka_50", "ka_52", "yak_38")):
        return "gsh23_23mm"

    # 4. 20mm Cannons
    # 4.1 US 20mm AN/M2 & AN/M3 (AD-4, AD-2, F8F-1B, F4U-4B, Early US Jets)
    if any(x in combined for x in ("f8f1b", "f8f_1b", "f8f-1b", "ad_4", "ad4", "ad_2", "ad2", "a_1h", "f4u_4b", "f4u_7", "f9f", "f2h", "f3h", "f7f", "sb2c", "au_1", "am_1", "b_57b")):
        return "us_20mm"

    # 4.2 M61 Vulcan 20mm (Modern US Fighters)
    if any(x in combined for x in ("f_14", "f14", "f_15", "f15", "f_16", "f16", "f_4", "f4", "f_104", "f104", "f_105", "f_111", "a_7", "a7", "f_20")):
        return "m61_vulcan_20mm"

    # 4.3 Colt M39 20mm (F-100, F-5, F-8 Crusader)
    if any(x in combined for x in ("f_100", "f100", "f_5e", "f_5a", "f_5c", "f5e", "f5a", "f5c", "f_5", "f5", "crusader", "f_8e", "f_8c", "f8e", "f8c", "f_86h")):
        return "colt_m39_20mm"

    # 4.4 Hispano 20mm (British)
    if any(x in combined for x in ("spitfire", "tempest", "typhoon", "meteor", "vampire", "venom", "sea_fury", "mosquito", "beaufighter", "sea_hawk", "canberra", "javelin", "swift", "wyvern", "hornet", "firebrand", "firefly")):
        return "hispano_20mm"

    # 4.5 German 20mm (MG 151 & MG FF)
    if any(x in combined for x in ("bf_109", "bf109", "fw_190", "fw190", "ta_152", "do_335", "me_410", "he_219", "ju_87d", "ju_288", "ar_234")):
        if any(x in combined for x in ("e_1", "e_3", "e_4", "b_1", "b_2", "109e")):
            return "mgff_20mm"
        return "mg151_20mm"

    # 4.6 Soviet 20mm (ShVAK / B-20)
    if any(x in combined for x in ("la_5", "la_7", "la_9", "la_11", "il_2", "il_10", "i_16", "i_185", "tu_2")) or ("yak" in combined and not any(k in combined for k in ("yak_9k", "yak9k", "yak_9t", "yak9t", "yak_3t"))):
        return "shvak_20mm"

    # 4.7 Japanese 20mm (Type 99 / Ho-5)
    if any(x in combined for x in ("a6m", "zero", "j2m", "n1k", "b7a2", "g4m")):
        return "type99_20mm"
    if any(x in combined for x in ("ki_44", "ki_84", "ki_61", "ki_100")):
        return "ho5_20mm"

    # 5. Heavy MGs (12.7mm - 13.2mm)
    if any(x in combined for x in ("j21", "b18", "t18", "j22", "sweden")):
        return "akan_13mm"
    if any(x in combined for x in ("f8f", "bearcat", "p_51", "p51", "p_47", "p47", "f86", "sabre", "f4u", "f6f", "f4f", "p_38", "p_39", "p_40", "p_63", "b_17", "b_24", "b_29", "a_26", "a_20", "pbj")):
        return "browning_50"

    # 6. Fallback to dynamic_cal if explicitly provided and within valid range
    if dynamic_cal and 0.005 <= dynamic_cal <= 0.100:
        if 0.0350 <= dynamic_cal <= 0.0400: return "ns37_37mm"
        if 0.0285 <= dynamic_cal <= 0.0320: return "aden_defa_30mm"
        if 0.0260 <= dynamic_cal <= 0.0280: return "bk27_27mm"
        if 0.0220 <= dynamic_cal <= 0.0245: return "gsh23_23mm"
        if 0.0185 <= dynamic_cal <= 0.0215: return "us_20mm"
        if 0.0120 <= dynamic_cal <= 0.0140: return "browning_50"

    return "default_air"


def get_aircraft_ballistic_profile(unit_key="", path="", display_name="", dynamic_cal=None, info_ptr=0):
    """
    สร้างและคืนค่า Ballistics Profile สำหรับอากาศยาน โดยผสาน Dynamic Caliber จาก Unit Memory
    และ Aircraft Armament Database เข้าด้วยกันอย่างเสถียรและแม่นยำ 100%
    """
    fam = resolve_aircraft_gun_family(unit_key, path, display_name, dynamic_cal)
    spec = AIRCRAFT_BALLISTIC_DB.get(fam, AIRCRAFT_BALLISTIC_DB["default_air"])

    cal = float(dynamic_cal) if (dynamic_cal and 0.005 <= dynamic_cal <= 0.100) else float(spec["caliber"])

    return {
        "weapon_ptr": info_ptr if info_ptr else 0x41720000,
        "bullet_type_idx": 0,
        "model_enum": 0,
        "speed": float(spec["speed"]),
        "mass": float(spec["mass"]),
        "caliber": cal,
        "cx": float(spec["cx"]),
        "max_distance": float(spec["max_distance"]),
        "vel_range": (0.0, 0.0),
        "vel_range_addr": 0,
        "drag_valid": True,
        "is_valid": True,
    }



# Persistence System

ไฟล์นี้สรุประบบ persistence สำหรับจัดการ Struct Offsets ที่เปลี่ยนแปลงตาม Build ของเกม War Thunder บน Linux

## เป้าหมาย

- ใช้ `DNA scanner` เป็น baseline ในการค้นหาโครงสร้างใน memory
- ใช้ tools เฉพาะทางเพื่อยืนยัน offset/runtime layout ที่ถูกต้องแม่นยำ
- บันทึกผลลง persistence พร้อม `build_fingerprint`
- ป้องกันการใช้ offset เก่ากับ binary คนละ build
- ยอมให้อัปเดต offset ลง persistence ได้ทันทีเมื่อตรวจพบ offset ใหม่ โดยไม่บล็อกด้วย confidence เก่า
- **Zero Startup Crash (No `sys.exit(1)`):** หาก persistence สูญหายหรือไม่ตรงกับ build ปัจจุบัน ระบบจะใช้ fallback offsets ที่ยืนยันแล้ว และทำ Runtime Auto-Sync บันทึกไฟล์ใหม่ให้อัตโนมัติทันที

---

## Smart Fingerprint Policy

`build_fingerprint` เก็บข้อมูล 3 ค่า:
1. `path`: พาทของไฟล์ไบนารีเกมหลัก (`/home/xda-7/MyGames/WarThunder/linux64/aces`)
2. `size`: ขนาดไฟล์ไบนารีเป็น byte (เช่น `180341376`)
3. `mtime_ns`: Timestamp แก้ไขไฟล์ระดับ nanosecond

### ตรรกะการตรวจสอบ (`_fingerprint_matches`):
- **Path Check:** ตรวจสอบว่าไฟล์ไบนารียังเป็นเกมเดียวกันและมีอยู่จริง
- **Size Check:** ตรวจสอบขนาดของไฟล์ไบนารีอย่างเข้มงวด หากเกมมีการออก Patch หรือ Update ขนาดไฟล์จะเปลี่ยน ทำให้ระบบตรวจพบว่า build เปลี่ยนแปลงทันที
- **Relaxed mtime_ns:** ผ่อนปรนไม่นำ `mtime_ns` มาตัดสินความเข้ากันได้ เพื่อป้องกันไม่ให้ persistence กลายเป็น invalid จากการแตะไฟล์ (touch) หรือ filesystem metadata operations

---

## Runtime Auto-Sync & Zero Hard Crash Policy

เดิมทีระบบมีการเรียก `sys.exit(1)` หากตรวจพบว่าไฟล์ persistence ของ Bounding Box หรือ Ballistic ขาดหายหรือไม่ตรง build ซึ่งทำให้ผู้ใช้ไม่สามารถเปิดใช้งานโปรแกรมได้จนกว่าจะรัน dumper ด้วยมือ

**การปรับปรุงใหม่:**
- **ลบคำสั่ง `sys.exit(1)` ออกทั้งหมดจากกระบวนการโหลด Persistence**
- หาก persistence ขาดหายหรือ fingerprint ไม่ตรง:
  1. ระบบจะโหลดค่า Default Offset ที่ผ่านการตรวจสอบแล้วเป็น Fallback
  2. ระบบจะเรียกตัวเขียน Persistence เพื่อ Auto-Sync ข้อมูลและ `build_fingerprint` ปัจจุบันลงในโฟลเดอร์ `config/` ทันที
  3. สามารถบูตระบบต่อไปได้โดยไม่หยุดชะงัก

| Persistence | Fallback Default | Auto-Sync Writer |
|---|---|---|
| `unit_bbox_persistence.json` | `bbmin=0x260, bbmax=0x26c` | `_write_unit_bbox_persistence` (scanner/overlay) |
| `ground_subclass_persistence.json` | `off=0xf68, mask=0x1f00` | `_write_ground_subclass_persistence` (overlay) |
| `unit_status_persistence.json` | Unit status offsets plus `player_info_identity_candidate_off=0xb0` (PlayerInfo-relative candidate; not verified as MemberId) | `_write_unit_status_persistence` (scanner Phase 4) |
| `view_matrix_persistence.json` | `camera=0x660, matrix=0x1d8` | `_write_view_matrix_persistence` (scanner Phase 8) |
| `ballistic_layout_persistence.json` | Dynamic memory layout จาก `w_ptr` | `_write_ballistic_persistence` (overlay/scanner) |

---

## Persistence ที่รองรับใน `config/`

- `config/view_matrix_persistence.json`
- `config/unit_bbox_persistence.json`
- `config/ballistic_layout_persistence.json`
- `config/barrel_offset_persistence.json`
- `config/ground_subclass_persistence.json`
- `config/unit_status_persistence.json`
- `config/ecs_persistence.json`

## Schema หลัก

ทุกไฟล์จะมี schema มาตรฐานดังนี้:

- `updated_at`: วันเวลาที่อัปเดต (ISO 8601)
- `source`: แหล่งที่มาของข้อมูล (เช่น `scanner_auto_sync`, `bbox_dumper_manual_write`)
- `updated_by_tool`: เครื่องมือที่เขียนไฟล์ (เช่น `scanner`, `radar_overlay`, `bbox_dumper`)
- `confidence`: ระดับความเชื่อมั่น (0.0 - 1.0)
- `build_fingerprint`: ข้อมูล `path`, `size`, `mtime_ns` ของไฟล์ `aces`

---

## Confidence Policy (ยกเลิกการบล็อก / Disabled)

> [!IMPORTANT]
> **ระบบไม่บล็อกการเขียนทับด้วย Confidence Policy อีกต่อไป (`_can_overwrite_persistence` return `True` เสมอ):**
> เดิมทีระบบเคยป้องกันไม่ให้เครื่องมือที่มี `confidence` ต่ำกว่าเขียนทับไฟล์ persistence เดิม แต่เมื่อเกมมีการอัปเดต แม้ auto tool หรือ scanner จะให้ค่า confidence ตัวเลขที่ต่ำกว่า (เช่น 0.72) แต่หากตรวจพบ offset ใหม่ที่ถูกต้อง ระบบจะไม่ถูกบล็อก และสามารถอัปเดตลง persistence ได้ทันที

---

## Tools เฉพาะทางในโฟลเดอร์ `tools/`

เก็บไว้ที่ root `tools/`:

- `tools/find_real_matrix.py`
  - ยืนยัน `camera_off` และ `matrix_off`
  - รองรับ flag `--write-persistence --camera-off <off> --matrix-off <off>`
  - เขียน `view_matrix_persistence.json`

- `tools/bbox_dumper.py`
  - ยืนยัน `bbmin_off` และ `bbmax_off`
  - รองรับ flag `--write-persistence --bbmin-off <off> --bbmax-off <off>`
  - เขียน `unit_bbox_persistence.json`

- `tools/ballistic_layout_dumper.py`
  - ยืนยัน ballistic layout จาก `w_ptr` หรือ singleton
  - เขียน `ballistic_layout_persistence.json`

- `tools/barrel_offset_dumper.py`
  - ยืนยัน AnimChar bone tree, WTM array และ Barrel matrix offsets
  - เขียน `barrel_offset_persistence.json`

- `tools/subclass_offset_dumper.py`
  - ยืนยัน Ground Unit Subclass Enum Offsets (`LT`, `MT`, `HT`, `TD`, `AA`) ด้วยระบบ Ground Truth Verification (`0xf68`)
  - เขียน `ground_subclass_persistence.json`

- `tools/unit_status_dumper.py`
  - ยืนยัน InvulTimer, Invulnerable, UnitState, PlayerInfo, UnitTeam, UnitInfo, และ UnitType
  - เขียน `unit_status_persistence.json`

---

## Recommended Workflow

1. เมื่อเปิดเกมหรือรันโปรแกรม `scanner` และ `radar_overlay` จะ bootstrap และ auto-sync persistence อัตโนมัติ
2. หากมีเกมอัปเดตใหม่ (`size` เปลี่ยน) ระบบจะสแกนใหม่และ auto-sync ทันทีโดยไม่ crash
3. สามารถรัน tools ใน `tools/` เพื่อ calibrate หรือ override ค่า offset อย่างละเอียดได้ตลอดเวลา

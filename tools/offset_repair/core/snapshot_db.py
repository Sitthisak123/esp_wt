import os
import sys
import json
import sqlite3
import datetime

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
DEFAULT_DB_PATH = os.path.join(PROJECT_ROOT, "snapshots", "samples.db")


def normalize_unit_name(name: str) -> str:
    """ลบอักขระพิเศษ เว้นวรรคที่ไม่เท่ากัน และแปลงเป็นตัวพิมพ์เล็ก"""
    if not name:
        return ""
    return name.replace('\xa0', ' ').strip().lower()


def is_unit_matched(name_a: str, name_b: str) -> bool:
    """ตรวจสอบว่าชื่อยูนิตทั้งสองตรงกันหรือไม่"""
    if not name_a or not name_b:
        return False
    norm_a = normalize_unit_name(name_a)
    norm_b = normalize_unit_name(name_b)
    return norm_a == norm_b or norm_a in norm_b or norm_b in norm_a


class SnapshotDB:
    def __init__(self, db_path=DEFAULT_DB_PATH):
        self.db_path = db_path
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self.init_db()

    def get_connection(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def init_db(self):
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT UNIQUE NOT NULL,
                    vehicle_name TEXT NOT NULL,
                    vehicle_type TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    build_fingerprint TEXT,
                    data_json TEXT NOT NULL,
                    raw_buffer BLOB
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)
            conn.commit()

    # ===================================================
    # Unit Binding Management
    # ===================================================
    def get_binded_unit(self) -> str:
        """
        ดึงชื่อยูนิตที่ผูกไว้กับระบบ (Binded Unit)
        ถ้ายังไม่มีการบันทึกใน settings จะอ่านจาก Snapshot ตัวล่าสุดเป็นค่าเริ่มต้น
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM settings WHERE key = 'binded_unit'")
            row = cursor.fetchone()
            if row and row["value"]:
                return row["value"]

            # Fallback: อ่าน vehicle_name จาก Snapshot ตัวล่าสุด
            cursor.execute("SELECT vehicle_name FROM snapshots ORDER BY id DESC LIMIT 1")
            snap_row = cursor.fetchone()
            if snap_row and snap_row["vehicle_name"]:
                binded = snap_row["vehicle_name"]
                cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('binded_unit', ?)", (binded,))
                conn.commit()
                return binded

        return ""

    def set_binded_unit(self, unit_name: str):
        """กำหนดชื่อยูนิตที่ผูกไว้กับ Snapshot ในระบบ"""
        cleaned = (unit_name or "").strip()
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('binded_unit', ?)", (cleaned,))
            conn.commit()

    def list_distinct_units(self) -> list[str]:
        """คืนรายชื่อยูนิตทั้งหมดที่มี Snapshot ในระบบ (ไม่ซ้ำกัน)"""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT DISTINCT vehicle_name FROM snapshots WHERE vehicle_name IS NOT NULL AND vehicle_name != '' ORDER BY vehicle_name ASC")
            rows = cursor.fetchall()
            return [r["vehicle_name"] for r in rows]

    def get_binded_snapshot(self, unit_name: str = None) -> dict:
        """
        ดึง Snapshot ตัวล่าสุดของยูนิตที่ผูกไว้โดยเฉพาะ
        (ถ้าไม่ระบุ unit_name จะใช้ get_binded_unit())
        *หากไม่พบ Snapshot ของยูนิตนี้ จะคืน None เสมอ ไม่ fallback ข้ามยูนิต*
        """
        target_unit = unit_name or self.get_binded_unit()
        if not target_unit:
            return None

        all_snaps = self.get_all_snapshots()
        matching_snaps = [s for s in all_snaps if is_unit_matched(s.get("vehicle_name", ""), target_unit)]
        if not matching_snaps:
            return None

        def snap_quality_score(s):
            d = s.get("data", {})
            au = d.get("all_units", [])
            if not au:
                return 0
            # ข้อมูลที่เป็น dummy unit_id=1 ทั้งหมดให้คะแนนต่ำกว่าข้อมูลจริง
            if all(u.get("unit_id") == 1 for u in au):
                return 1
            return 10 + len(au)

        matching_snaps.sort(key=lambda s: (snap_quality_score(s), s.get("id", 0)))
        return matching_snaps[-1]

    def get_all_snapshots_for_unit(self, unit_name: str) -> list[dict]:
        """ดึงรายการ Snapshot ทั้งหมดที่เป็นของยูนิตนี้"""
        if not unit_name:
            return []
        all_snaps = self.get_all_snapshots()
        return [s for s in all_snaps if is_unit_matched(s.get("vehicle_name", ""), unit_name)]

    # ===================================================
    # Snapshot CRUD
    # ===================================================
    def save_snapshot(self, name, vehicle_name, vehicle_type, data_dict, raw_buffer=None, build_fingerprint=None):
        created_at = datetime.datetime.now().isoformat()
        data_json = json.dumps(data_dict, ensure_ascii=False)
        fp_json = json.dumps(build_fingerprint, ensure_ascii=False) if build_fingerprint else None

        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT OR REPLACE INTO snapshots (name, vehicle_name, vehicle_type, created_at, build_fingerprint, data_json, raw_buffer)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (name, vehicle_name, vehicle_type, created_at, fp_json, data_json, raw_buffer))
            conn.commit()

            # Auto-bind to this vehicle if no binded_unit is set yet
            cursor.execute("SELECT value FROM settings WHERE key = 'binded_unit'")
            row = cursor.fetchone()
            if not row or not row["value"]:
                cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('binded_unit', ?)", (vehicle_name,))
                conn.commit()

            return cursor.lastrowid

    def add_snapshot(self, snapshot_name=None, vehicle_name=None, vehicle_type=None, data=None, name=None, data_dict=None, bind_immediately=True, **kwargs):
        """Helper / Alias method สำหรับเพิ่ม Snapshot พร้อมตั้งค่า Bind ทันที"""
        final_name = snapshot_name or name or f"snap_{int(datetime.datetime.now().timestamp())}"
        final_vname = vehicle_name or kwargs.get("unit_name", "Unknown")
        final_vtype = vehicle_type or "unknown"
        final_data = data if data is not None else (data_dict or {})
        rowid = self.save_snapshot(
            name=final_name,
            vehicle_name=final_vname,
            vehicle_type=final_vtype,
            data_dict=final_data,
            raw_buffer=kwargs.get("raw_buffer"),
            build_fingerprint=kwargs.get("build_fingerprint")
        )
        if bind_immediately and final_vname and final_vname != "Unknown":
            self.set_binded_unit(final_vname)
        return rowid


    def delete_snapshot(self, snapshot_id_or_name):
        with self.get_connection() as conn:
            cursor = conn.cursor()
            if isinstance(snapshot_id_or_name, int) or (isinstance(snapshot_id_or_name, str) and snapshot_id_or_name.isdigit()):
                cursor.execute("DELETE FROM snapshots WHERE id = ?", (int(snapshot_id_or_name),))
            else:
                cursor.execute("DELETE FROM snapshots WHERE name = ?", (str(snapshot_id_or_name),))
            conn.commit()
            return cursor.rowcount > 0

    def clear_all_snapshots(self):
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM snapshots")
            cursor.execute("DELETE FROM sqlite_sequence WHERE name = 'snapshots'")
            cursor.execute("DELETE FROM settings WHERE key = 'binded_unit'")
            conn.commit()
            return cursor.rowcount

    def list_snapshots(self):
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT id, name, vehicle_name, vehicle_type, created_at, build_fingerprint FROM snapshots ORDER BY id DESC")
            rows = cursor.fetchall()
            return [dict(r) for r in rows]

    def get_snapshot(self, snapshot_id_or_name):
        with self.get_connection() as conn:
            cursor = conn.cursor()
            if isinstance(snapshot_id_or_name, int) or (isinstance(snapshot_id_or_name, str) and snapshot_id_or_name.isdigit()):
                cursor.execute("SELECT * FROM snapshots WHERE id = ?", (int(snapshot_id_or_name),))
            else:
                cursor.execute("SELECT * FROM snapshots WHERE name = ?", (str(snapshot_id_or_name),))
            row = cursor.fetchone()
            if not row:
                return None
            res = dict(row)
            try:
                res["data"] = json.loads(res["data_json"])
            except Exception:
                res["data"] = {}
            if res.get("build_fingerprint"):
                try:
                    res["build_fingerprint"] = json.loads(res["build_fingerprint"])
                except Exception:
                    pass
            return res

    def get_all_snapshots(self):
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM snapshots ORDER BY id ASC")
            rows = cursor.fetchall()
            result = []
            for row in rows:
                item = dict(row)
                try:
                    item["data"] = json.loads(item["data_json"])
                except Exception:
                    item["data"] = {}
                result.append(item)
            return result

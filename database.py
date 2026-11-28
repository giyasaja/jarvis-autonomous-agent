import sqlite3
from datetime import datetime

DB_NAME = "binusmaya_state.db"

def init_db():
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    
    # Tabel 1: Mencatat tugas/forum yang sudah pernah dideteksi
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS seen_items (
            item_id TEXT PRIMARY KEY,
            category TEXT,       -- 'assignment' atau 'forum'
            course_name TEXT,
            title TEXT,
            detected_at TEXT
        )
    """)
    
    # Tabel 2: Menyimpan snapshot jadwal terakhir untuk mendeteksi perubahan
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS schedule_snapshot (
            schedule_key TEXT PRIMARY KEY, -- kombinasi tanggal + matkul
            course_name TEXT,
            class_time TEXT,
            room_or_mode TEXT,
            updated_at TEXT
        )
    """)
    
    conn.commit()
    conn.close()

def is_item_new(item_id: str) -> bool:
    """Mengecek apakah tugas/forum ini belum pernah diproses."""
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT 1 FROM seen_items WHERE item_id = ?", (item_id,))
    exists = cursor.fetchone()
    conn.close()
    return exists is None

def mark_item_seen(item_id: str, category: str, course_name: str, title: str):
    """Menyimpan tugas/forum baru ke database agar tidak memicu notif ganda."""
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("""
        INSERT OR IGNORE INTO seen_items (item_id, category, course_name, title, detected_at)
        VALUES (?, ?, ?, ?, ?)
    """, (item_id, category, course_name, title, datetime.now().isoformat()))
    conn.commit()
    conn.close()

def check_schedule_change(schedule_key: str, course_name: str, class_time: str, room_or_mode: str) -> str | None:
    """
    Membandingkan jadwal saat ini dengan database.
    Mengembalikan pesan perubahan jika berbeda, atau None jika jadwal baru/sama.
    """
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT class_time, room_or_mode FROM schedule_snapshot WHERE schedule_key = ?",
        (schedule_key,)
    )
    row = cursor.fetchone()
    
    change_message = None
    if row is None:
        # Jadwal baru pertama kali dicatat
        cursor.execute("""
            INSERT INTO schedule_snapshot (schedule_key, course_name, class_time, room_or_mode, updated_at)
            VALUES (?, ?, ?, ?, ?)
        """, (schedule_key, course_name, class_time, room_or_mode, datetime.now().isoformat()))
    else:
        old_time, old_room = row
        if old_time != class_time or old_room != room_or_mode:
            change_message = (
                f"PERUBAHAN JADWAL [{course_name}]: "
                f"Semula ({old_time} | {old_room}) berubah menjadi ({class_time} | {room_or_mode})"
            )
            cursor.execute("""
                UPDATE schedule_snapshot
                SET class_time = ?, room_or_mode = ?, updated_at = ?
                WHERE schedule_key = ?
            """, (class_time, room_or_mode, datetime.now().isoformat(), schedule_key))
            
    conn.commit()
    conn.close()
    return change_message


def get_lms_items(limit: int = 30, include_reminders: bool = False) -> list[dict]:
    """Mengambil daftar tugas, pengumuman, dan diskusi forum terbaru dari tabel seen_items."""
    init_db()
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    if include_reminders:
        cursor.execute(
            """
            SELECT item_id, category, course_name, title, detected_at
            FROM seen_items
            ORDER BY detected_at DESC
            LIMIT ?
            """,
            (limit,),
        )
    else:
        cursor.execute(
            """
            SELECT item_id, category, course_name, title, detected_at
            FROM seen_items
            WHERE category != 'class_reminder'
            ORDER BY detected_at DESC
            LIMIT ?
            """,
            (limit,),
        )
    rows = cursor.fetchall()
    conn.close()
    return [
        {
            "item_id": row[0],
            "category": row[1],
            "course_name": row[2],
            "title": row[3],
            "detected_at": row[4],
        }
        for row in rows
    ]


def get_schedule_snapshots() -> list[dict]:
    """Mengambil snapshot jadwal kuliah terkini dari tabel schedule_snapshot."""
    init_db()
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT schedule_key, course_name, class_time, room_or_mode, updated_at
        FROM schedule_snapshot
        ORDER BY updated_at DESC
        """
    )
    rows = cursor.fetchall()
    conn.close()
    return [
        {
            "schedule_key": row[0],
            "course_name": row[1],
            "class_time": row[2],
            "room_or_mode": row[3],
            "updated_at": row[4],
        }
        for row in rows
    ]


def get_lms_dashboard_state(limit: int = 30) -> dict:
    """Mengembalikan ringkasan tugas/forum dan jadwal kuliah yang tersimpan di database SQLite."""
    return {
        "items": get_lms_items(limit=limit, include_reminders=False),
        "schedules": get_schedule_snapshots(),
    }
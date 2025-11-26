import sqlite3
import threading
import json
from datetime import datetime, date
from typing import Optional, Dict, Any, List

DB_PATH = "clients.db"
lock = threading.Lock()


# ============================
# ИНИЦИАЛИЗАЦИЯ БАЗЫ
# ============================

def init_db():
    """Создаёт таблицу clients, если её нет."""
    with lock:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("""
        CREATE TABLE IF NOT EXISTS clients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            studio_id TEXT NOT NULL,
            username TEXT,
            phone TEXT,
            birthday TEXT,
            first_contact_date TEXT,
            last_interaction_date TEXT,
            session_datetime TEXT,
            status TEXT,
            flags TEXT
        );
        """)
        conn.commit()
        conn.close()


# ============================
# ВНУТРЕННИЕ ВСПОМОГАТЕЛИ
# ============================

def _load_flags(row: sqlite3.Row) -> Dict[str, Any]:
    try:
        return json.loads(row["flags"]) if row["flags"] else {}
    except:
        return {}


def _save_flags(flags: Dict[str, Any]) -> str:
    return json.dumps(flags, ensure_ascii=False)


# ============================
# ОБЩИЕ АПИ
# ============================

def ensure_client(user_id: int, studio_id: str, username: str) -> Dict[str, Any]:
    """Создаёт карточку клиента, если её нет."""
    with lock:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        c = conn.cursor()

        c.execute("SELECT * FROM clients WHERE user_id=? AND studio_id=?", (user_id, studio_id))
        row = c.fetchone()

        today = date.today().isoformat()

        if row:
            # обновляем last_interaction_date
            flags = _load_flags(row)
            c.execute("""
                UPDATE clients
                SET username=?, last_interaction_date=?
                WHERE user_id=? AND studio_id=?
            """, (username, today, user_id, studio_id))
            conn.commit()
            conn.close()
            return dict(row)

        # создаём нового клиента
        flags = {}
        c.execute("""
            INSERT INTO clients (
                user_id, studio_id, username,
                first_contact_date, last_interaction_date,
                status, flags
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (user_id, studio_id, username, today, today, "lead", _save_flags(flags)))

        conn.commit()
        conn.close()

        return {
            "user_id": user_id,
            "studio_id": studio_id,
            "username": username,
            "first_contact_date": today,
            "last_interaction_date": today,
            "status": "lead",
            "flags": {}
        }


def update_client(user_id: int, studio_id: str, fields: Dict[str, Any]):
    """Обновляет любые поля карточки клиента."""
    if not fields:
        return

    set_parts = []
    values = []

    if "flags" in fields:
        fields["flags"] = _save_flags(fields["flags"])

    for k, v in fields.items():
        set_parts.append(f"{k}=?")
        values.append(v)

    values.append(user_id)
    values.append(studio_id)

    query = f"UPDATE clients SET {', '.join(set_parts)} WHERE user_id=? AND studio_id=?"

    with lock:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute(query, values)
        conn.commit()
        conn.close()


def get_client(user_id: int, studio_id: str) -> Optional[Dict[str, Any]]:
    with lock:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        c = conn.cursor()

        c.execute("SELECT * FROM clients WHERE user_id=? AND studio_id=?", (user_id, studio_id))
        row = c.fetchone()
        conn.close()

        if not row:
            return None

        flags = _load_flags(row)
        d = dict(row)
        d["flags"] = flags
        return d


def list_by_status(studio_id: str, status: Optional[str] = None) -> List[Dict[str, Any]]:
    with lock:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        c = conn.cursor()

        if status:
            c.execute("SELECT * FROM clients WHERE studio_id=? AND status=?", (studio_id, status))
        else:
            c.execute("SELECT * FROM clients WHERE studio_id=?", (studio_id,))

        rows = c.fetchall()
        conn.close()

        res = []
        for row in rows:
            d = dict(row)
            d["flags"] = _load_flags(row)
            res.append(d)
        return res


def set_client_status(user_id: int, studio_id: str, status: str):
    update_client(user_id, studio_id, {"status": status})


def set_session(user_id: int, studio_id: str, dt: datetime):
    update_client(
        user_id,
        studio_id,
        {
            "session_datetime": dt.isoformat(timespec="minutes")
        }
    )


def delete_studio(studio_id: str):
    """Удаляет ВСЮ базу студии."""
    with lock:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("DELETE FROM clients WHERE studio_id=?", (studio_id,))
        conn.commit()
        conn.close()


def export_csv(studio_id: str, out_path: str):
    """Экспортирует базу студии в CSV."""
    import csv

    with lock:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        c.execute("SELECT * FROM clients WHERE studio_id=?", (studio_id,))
        rows = c.fetchall()
        conn.close()

    if not rows:
        with open(out_path, "w", encoding="utf-8") as f:
            f.write("Нет данных")
        return

    keys = rows[0].keys()
    with open(out_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(keys)
        for row in rows:
            writer.writerow([row[k] for k in keys])

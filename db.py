import sqlite3
import os

DB_PATH = "clients.db"

def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    # Основная таблица клиентов всех студий
    cur.execute("""
    CREATE TABLE IF NOT EXISTS clients (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        username TEXT,
        studio_id TEXT NOT NULL,
        phone TEXT,
        birthday TEXT,
        first_contact_date TEXT,
        last_interaction_date TEXT,
        status TEXT,
        session_datetime TEXT,
        flags TEXT DEFAULT '{}'
    );
    """)

    # Таблица для pending_admin_replies
    cur.execute("""
    CREATE TABLE IF NOT EXISTS admin_replies (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        bot_token TEXT NOT NULL,
        admin_message_id INTEGER NOT NULL,
        client_id INTEGER NOT NULL,
        studio_id TEXT,
        contacts_text TEXT
    );
    """)

    # Лимиты генерации
    cur.execute("""
    CREATE TABLE IF NOT EXISTS image_limits (
        bot_token TEXT PRIMARY KEY,
        date TEXT,
        count INTEGER
    );
    """)

    conn.commit()
    conn.close()
    print("✔️ База данных создана и готова к работе.")

if __name__ == "__main__":
    init_db()

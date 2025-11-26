import sqlite3

DB_PATH = "clients.db"  # если файл лежит рядом с этим скриптом

conn = sqlite3.connect(DB_PATH)
cur = conn.cursor()

# смотрим текущие колонки
cur.execute("PRAGMA table_info(clients)")
cols = [row[1] for row in cur.fetchall()]
print("Текущие поля в таблице clients:", cols)

# добавляем created_at, если её нет
if "created_at" not in cols:
    print("Добавляю колонку created_at...")
    cur.execute("ALTER TABLE clients ADD COLUMN created_at TEXT")

# добавляем updated_at, если её нет (на будущее)
if "updated_at" not in cols:
    print("Добавляю колонку updated_at...")
    cur.execute("ALTER TABLE clients ADD COLUMN updated_at TEXT")

conn.commit()
conn.close()
print("Готово.")

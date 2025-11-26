import os
import json
import sqlite3
import requests
from datetime import datetime
from openai import OpenAI

# ============================================================
#  ИНИЦИАЛИЗАЦИЯ OPENAI
# ============================================================

client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))

DB_PATH = "clients.db"


# ============================================================
#  БАЗА ДАННЫХ
# ============================================================

def get_db():
    return sqlite3.connect(DB_PATH, check_same_thread=False)


def init_db():
    db = get_db()
    cur = db.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS clients (
            studio_id TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            username TEXT,
            history TEXT DEFAULT '[]',
            flags TEXT DEFAULT '{}',
            request_state TEXT DEFAULT '{}',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (studio_id, user_id)
        )
    """)
    db.commit()
    db.close()


# Инициализация базы при загрузке
init_db()


# ============================================================
#  ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ============================================================

def load_json(s, default):
    try:
        return json.loads(s) if s else default
    except:
        return default


def save_json(obj):
    return json.dumps(obj, ensure_ascii=False)


# ============================================================
#  ПОЛУЧЕНИЕ И СОХРАНЕНИЕ КЛИЕНТА
# ============================================================

def get_client_record(studio_id, user_id):
    db = get_db()
    cur = db.cursor()
    cur.execute(
        "SELECT username, history, flags, request_state FROM clients WHERE studio_id=? AND user_id=?",
        (studio_id, user_id)
    )
    row = cur.fetchone()
    db.close()

    if not row:
        return None

    username, history, flags, request_state = row
    return {
        "studio_id": studio_id,
        "user_id": user_id,
        "username": username,
        "history": load_json(history, []),
        "flags": load_json(flags, {}),
        "request_state": load_json(request_state, {})
    }


def save_client_record(rec):
    db = get_db()
    cur = db.cursor()
    cur.execute("""
        INSERT INTO clients (studio_id, user_id, username, history, flags, request_state, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(studio_id, user_id) DO UPDATE SET
            username=excluded.username,
            history=excluded.history,
            flags=excluded.flags,
            request_state=excluded.request_state,
            updated_at=CURRENT_TIMESTAMP
    """, (
        rec["studio_id"],
        rec["user_id"],
        rec["username"],
        save_json(rec["history"]),
        save_json(rec["flags"]),
        save_json(rec["request_state"]),
    ))
    db.commit()
    db.close()


def ensure_record(studio_id, user_id, username):
    rec = get_client_record(studio_id, user_id)
    if rec:
        if username and rec["username"] != username:
            rec["username"] = username
            save_client_record(rec)
        return rec

    rec = {
        "studio_id": studio_id,
        "user_id": user_id,
        "username": username,
        "history": [],
        "flags": {},
        "request_state": {}
    }
    save_client_record(rec)
    return rec
from openai import OpenAI
import config
from collections import defaultdict, deque
import threading
import logging
import json
import requests
import re
import os
import base64
import sqlite3
from datetime import date, datetime, timedelta
from typing import Optional, Dict, Any, Tuple, List

logger = logging.getLogger("gpt_chat")
logger.setLevel(logging.INFO)

# ======================= OpenAI клиент =======================

client = OpenAI(api_key=getattr(config, "OPENAI_API_KEY", None))

# ======================= Пути и директории =======================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DB_PATH = os.path.join(BASE_DIR, "clients.db")

CLIENTS_DIR = os.path.join(BASE_DIR, "clients_json_backup")
os.makedirs(CLIENTS_DIR, exist_ok=True)

IMAGE_LIMITS_DIR = os.path.join(BASE_DIR, "image_limits")
os.makedirs(IMAGE_LIMITS_DIR, exist_ok=True)

GENERATED_IMAGES_DIR = os.path.join(BASE_DIR, "generated_images")
os.makedirs(GENERATED_IMAGES_DIR, exist_ok=True)

# ======================= Глобальное состояние в памяти =======================

# История диалогов в памяти (для промпта GPT), по user_id
user_histories = defaultdict(lambda: deque(maxlen=20))

# Телефоны, которые уже прислали
user_contacts: Dict[int, str] = {}

# История диалогов с админом (не с клиентом)
admin_histories = defaultdict(lambda: deque(maxlen=30))

# Лок на всякий случай
lock = threading.Lock()

# Пользователи, по которым уже отправлена заявка админу и мы ждём ответа
awaiting_admin_reply = set()

# Маппинг сообщений админу -> данные клиента (ключ: (bot_token, admin_message_id))
pending_admin_replies: Dict[tuple, Dict[str, Any]] = {}

# ======================= Вспомогательные функции =======================


def _normalize_studio_name(studio_name: str) -> str:
    s = (studio_name or "studio").strip().lower()
    s = re.sub(r"[^0-9a-zа-яё_-]+", "_", s, flags=re.IGNORECASE)
    if not s:
        s = "studio"
    return s


def get_studio_slug(studio_name: str) -> str:
    """
    Публичная обёртка — используется для healed_photos и т.п.
    """
    return _normalize_studio_name(studio_name)


# ======================= SQLite: инициализация =======================

def _get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    """
    Одна таблица clients для всех студий.
    Все «гибкие» поля лежат в JSON-поле flags.
    """
    conn = _get_conn()
    try:
        cur = conn.cursor()

        # Основная таблица клиентов
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS clients (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                studio_id       TEXT NOT NULL,
                user_id         INTEGER NOT NULL,
                username        TEXT,
                phone           TEXT,
                flags           TEXT NOT NULL DEFAULT '{}',
                created_at      TEXT NOT NULL,
                updated_at      TEXT NOT NULL
            )
            """
        )

        # Индексы на частые запросы
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_clients_studio_user "
            "ON clients(studio_id, user_id)"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_clients_studio "
            "ON clients(studio_id)"
        )

        # Таблица для истории сообщений (если когда-нибудь пригодится)
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                studio_id   TEXT NOT NULL,
                user_id     INTEGER NOT NULL,
                role        TEXT NOT NULL,
                content     TEXT NOT NULL,
                created_at  TEXT NOT NULL
            )
            """
        )

        conn.commit()
    finally:
        conn.close()


# Инициализируем базу при импорте
init_db()

# ======================= Работа с clients (flags JSON) =======================

BASE_KEYS = {"id", "studio_id", "user_id", "username", "phone", "created_at", "updated_at"}


def _parse_flags(flags_raw: Optional[str]) -> Dict[str, Any]:
    if not flags_raw:
        return {}
    try:
        data = json.loads(flags_raw)
        if isinstance(data, dict):
            return data
        return {}
    except Exception:
        return {}


def _compose_flags(rec: Dict[str, Any]) -> str:
    flags = {k: v for k, v in rec.items() if k not in BASE_KEYS}
    return json.dumps(flags, ensure_ascii=False)


def _row_to_rec(row: sqlite3.Row) -> Dict[str, Any]:
    if row is None:
        return {}
    base = {
        "id": row["id"],
        "studio_id": row["studio_id"],
        "user_id": row["user_id"],
        "username": row["username"],
        "phone": row["phone"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    flags = _parse_flags(row["flags"])
    base.update(flags)
    return base


def _load_client_rec(studio_name: str, user_id: int) -> Optional[Dict[str, Any]]:
    studio_id = get_studio_slug(studio_name)
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT * FROM clients WHERE studio_id = ? AND user_id = ? LIMIT 1",
            (studio_id, user_id),
        )
        row = cur.fetchone()
        if not row:
            return None
        return _row_to_rec(row)
    finally:
        conn.close()


def _save_client_rec(studio_name: str, rec: Dict[str, Any]) -> Dict[str, Any]:
    """
    Upsert без ON CONFLICT — сначала ищем, потом INSERT/UPDATE.
    Всё, что не входит в BASE_KEYS, кладём в flags(JSON).
    """
    if not studio_name or not rec:
        return rec

    studio_id = get_studio_slug(studio_name)
    user_id = rec.get("user_id")
    if not user_id:
        return rec

    now = datetime.utcnow().isoformat(timespec="seconds")

    conn = _get_conn()
    try:
        cur = conn.cursor()

        # Есть ли такая запись?
        cur.execute(
            "SELECT id FROM clients WHERE studio_id = ? AND user_id = ? LIMIT 1",
            (studio_id, user_id),
        )
        row = cur.fetchone()

        # Подготовка словаря
        db_rec = dict(rec)  # копия
        db_rec["studio_id"] = studio_id
        db_rec.setdefault("username", rec.get("username"))
        db_rec.setdefault("phone", rec.get("phone"))

        # Разбор на базовые поля и flags
        flags_json = _compose_flags(db_rec)

        if row is None:
            # INSERT
            created_at = now
            updated_at = now
            cur.execute(
                """
                INSERT INTO clients (studio_id, user_id, username, phone, flags, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    studio_id,
                    user_id,
                    db_rec.get("username"),
                    db_rec.get("phone"),
                    flags_json,
                    created_at,
                    updated_at,
                ),
            )
            rec_id = cur.lastrowid
            db_rec["id"] = rec_id
            db_rec["created_at"] = created_at
            db_rec["updated_at"] = updated_at
        else:
            # UPDATE
            rec_id = row["id"]
            updated_at = now
            cur.execute(
                """
                UPDATE clients
                SET username = ?, phone = ?, flags = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    db_rec.get("username"),
                    db_rec.get("phone"),
                    flags_json,
                    updated_at,
                    rec_id,
                ),
            )
            db_rec["id"] = rec_id
            # created_at не меняем — вытащим, если нужно
            cur.execute("SELECT created_at FROM clients WHERE id = ?", (rec_id,))
            created_row = cur.fetchone()
            db_rec["created_at"] = created_row["created_at"] if created_row else now
            db_rec["updated_at"] = updated_at

        conn.commit()
        return db_rec

    except Exception as e:
        logger.exception(f"Ошибка при сохранении клиента в БД: {e}")
        return rec
    finally:
        conn.close()


def _ensure_client_record(studio_name: str, user_id: int, username: str) -> Optional[Dict[str, Any]]:
    """
    Гарантирует наличие карточки клиента (даже если телефона ещё нет).
    """
    if not studio_name:
        return None

    with lock:
        rec = _load_client_rec(studio_name, user_id)
        today = date.today().isoformat()

        if rec is None:
            rec = {
                "user_id": user_id,
                "username": username,
                "status": "lead",
                "first_contact_date": today,
                "last_interaction_date": today,
            }
        else:
            # Обновим имя и дату последнего взаимодействия
            rec["username"] = username
            rec["last_interaction_date"] = today

        rec = _save_client_rec(studio_name, rec)
        return rec


def get_client_record(studio_name: str, user_id: int) -> Optional[Dict[str, Any]]:
    """
    Публичная функция — вернуть карточку клиента без изменений.
    """
    if not studio_name:
        return None
    with lock:
        return _load_client_rec(studio_name, user_id)


def update_client_record(studio_name: str, rec: Dict[str, Any]) -> None:
    """
    Публичная функция — сохранить изменённую карточку.
    """
    if not studio_name or not rec:
        return
    with lock:
        _save_client_rec(studio_name, rec)


def register_lead(user_id: int, username: str, phone: str, studio_name: str):
    """
    Регистрирует/обновляет лида в базе конкретной студии.
    """
    if not studio_name:
        return

    with lock:
        rec = _load_client_rec(studio_name, user_id)
        today = date.today().isoformat()
        if rec is None:
            rec = {
                "user_id": user_id,
                "username": username,
                "status": "lead",
                "first_contact_date": today,
                "last_interaction_date": today,
            }
        rec["phone"] = phone
        rec.setdefault("status", "lead")
        rec.setdefault("first_contact_date", today)
        rec["last_interaction_date"] = today
        _save_client_rec(studio_name, rec)


def set_client_status(user_id: int, studio_name: str, status: str):
    """
    Помечает запись как клиента/лида в рамках одной студии.
    status: 'lead' или 'client'
    """
    if not studio_name:
        return
    with lock:
        rec = _load_client_rec(studio_name, user_id)
        if not rec:
            return
        rec["status"] = status
        _save_client_rec(studio_name, rec)


def get_clients_by_status(studio_name: str, status: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    Возвращает список клиентов по студии и статусу ('lead' / 'client' / None — все).
    """
    if not studio_name:
        return []

    studio_id = get_studio_slug(studio_name)
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT * FROM clients WHERE studio_id = ?",
            (studio_id,),
        )
        rows = cur.fetchall()
    finally:
        conn.close()

    res = []
    for row in rows:
        rec = _row_to_rec(row)
        if status and rec.get("status") != status:
            continue
        res.append(rec)
    return res


def set_session_for_client(
    studio_name: str,
    user_id: int,
    username: str,
    session_dt: datetime,
):
    """
    Сохраняет дату/время сеанса в карточке клиента.
    Все триггеры (напоминание, заживление, отзывы) привязаны к этому полю.
    """
    if not studio_name:
        return

    with lock:
        rec = _load_client_rec(studio_name, user_id)
        if rec is None:
            rec = {
                "user_id": user_id,
                "username": username,
                "status": "client",
            }
        rec["username"] = username
        rec["status"] = rec.get("status", "client")
        rec["session_datetime"] = session_dt.isoformat(timespec="minutes")
        # Флаги автокасаний
        rec["session_reminder_sent"] = False
        rec["healing_7_sent"] = False
        rec["healing_14_sent"] = False
        rec["review_15_sent"] = False
        rec["awaiting_healed_photo"] = False
        rec["review_request_sent"] = False
        rec["review_done"] = False
        _save_client_rec(studio_name, rec)


# ======================= Лимиты генерации картинок =======================

def _get_image_limit_path(bot_token: str) -> str:
    base = (bot_token or "bot").split(":")[0]
    base = re.sub(r"[^0-9a-zA-Z_-]+", "_", base)
    if not base:
        base = "bot"
    return os.path.join(IMAGE_LIMITS_DIR, f"{base}.json")


def _load_image_limits(bot_token: str) -> Dict[str, Any]:
    path = _get_image_limit_path(bot_token)
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        logger.error(f"Не удалось загрузить лимиты картинок для бота: {e}")
        return {}


def _save_image_limits(bot_token: str, data: Dict[str, Any]) -> None:
    path = _get_image_limit_path(bot_token)
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"Не удалось сохранить лимиты картинок для бота: {e}")


def generate_admin_image(
    prompt: str,
    bot_token: str,
    studio_name: Optional[str] = None,
) -> Tuple[bool, str, Optional[str]]:
    """
    Генерация креативной картинки для администратора (DALL·E 2),
    с ограничением не более 10 изображений в сутки на один бот.
    Возвращает (успех, текстовое_сообщение, путь_к_файлу_или_None).
    """
    if not getattr(config, "OPENAI_API_KEY", None):
        return False, "AI-генерация изображений сейчас недоступна (нет ключа OpenAI).", None

    today = date.today().isoformat()
    limits = _load_image_limits(bot_token)
    cur_date = limits.get("date")
    cur_count = limits.get("count", 0)

    if cur_date != today:
        cur_date = today
        cur_count = 0

    if cur_count >= 10:
        return False, "Лимит генерации изображений на сегодня для этого бота уже исчерпан (10/10).", None

    studio_label = studio_name or "тату-студии"
    full_prompt = (
        f"Креативная иллюстрация в стиле, подходящем для тату-студии «{studio_label}». "
        f"Без текста на изображении. Тема: {prompt}"
    )

    try:
        resp = client.images.generate(
            model="dall-e-2",
            prompt=full_prompt,
            n=1,
            size="1024x1024",
        )
        if not resp.data:
            return False, "Не удалось получить изображение от модели.", None

        img_info = resp.data[0]
        b64 = getattr(img_info, "b64_json", None)
        if not b64:
            logger.error("Модель не вернула b64_json для изображения.")
            return False, "Не удалось получить файл изображения (только URL). Проверьте настройки.", None

        binary = base64.b64decode(b64)
        filename = f"{(bot_token or 'bot').split(':')[0]}_{today}_{cur_count + 1}.png"
        path = os.path.join(GENERATED_IMAGES_DIR, filename)
        with open(path, "wb") as f:
            f.write(binary)

        limits = {"date": today, "count": cur_count + 1}
        _save_image_limits(bot_token, limits)

        msg = "Готово. Вот вариант изображения по указанной теме."
        return True, msg, path

    except Exception as e:
        logger.exception(f"Ошибка при генерации изображения: {e}")
        return False, "Произошла ошибка при генерации изображения. Попробуйте позже.", None
# ======================= Системные промпты =======================


def build_system_prompt(studio_name: str, contacts_text: Optional[str]) -> str:
    """
    Строгий, премиальный стиль общения на «Вы».
    Бот не придумывает свободные даты и не назначает время сам.
    """
    base = (
        f"Ты — профессиональный администратор тату-студии «{studio_name}».\n"
        "Отвечай строго от лица этой студии.\n"
        "Стиль общения: на «Вы», деловой, премиальный, уверенный, без панибратства.\n"
        "Допустим лёгкий тёплый тон, но без лишнего юмора и смайликов.\n\n"
        "Правила:\n"
        "- Не придумывай фактов, которых нет в данных студии.\n"
        "- Если клиент уже описывал идею татуировки, часть тела или размер — не спрашивай об этом повторно, используй их ответы.\n"
        "- При первом обсуждении татуировки мягко уточни: что именно клиент хочет исполнить, на какую часть тела и есть ли примеры/эскизы.\n"
        "- Если речь идёт о записи на сеанс или консультацию — не назначай даты самостоятельно.\n"
        "- В таком случае объясни, что администратор уточнит свободное время у мастера и вернётся с предложением.\n"
        "- Не обещай конкретное время, не подтверждай запись — это делает живой администратор.\n"
        "- Если клиент просит рассчитать стоимость, собери необходимые параметры (примерный размер, часть тела, наличие старой тату и т.п.).\n"
        "- Не проси номер телефона дважды, если он уже был указан.\n"
    )
    if contacts_text:
        base += (
            "\nКонтакты студии (используй по смыслу, не цитируй полностью без повода):\n"
            f"{contacts_text}\n"
        )
    return base


def build_admin_prompt(studio_name: Optional[str]) -> str:
    """
    Промпт для диалога с администратором (внутренний помощник, не для клиентов).
    """
    label = studio_name or "тату-студии"
    return (
        f"Ты — интеллектуальный помощник администратора {label}.\n"
        "Твой собеседник — администратор студии, а НЕ клиент.\n"
        "Задача — помогать с текстами, формулировками, идеями рассылок, делать рассылки по запросу админитратора, генирайией картинок по зпросу администратора DALL·E 2 , ответами на сложные вопросы клиентов,\n"
        "но сам ты НИКОГДА не обращаешься к клиенту напрямую.\n\n"
        "Правила:\n"
        "- Отвечай так, как будто разговариваешь с коллегой-администратором.\n"
        "- Не проси номер телефона, не пиши фраз вроде «я передам мастеру».\n"
        "- Если админ просит текст для рассылки или ответ клиенту — выдай ЧЕРНОВИК(И) ДЛЯ КЛИЕНТА, чтобы админ сам их использовал.\n"
        "- Можно предлагать несколько вариантов формулировок.\n"
        "- Не придумывай технические факты (расписание и т.п.), если их нет в явном виде.\n"
        "- Фотографии никогда не считаются автоматически отправленными клиенту — ты только помогаешь с идеями.\n"
    )

# ======================= Отправка заявки админу =======================


def send_to_admin(
    user_id: int,
    username: str,
    history,
    bot_token: Optional[str],
    studio_name: Optional[str],
    contacts_text: Optional[str],
    admin_ids: Optional[List[int]] = None,
    extra_note: Optional[str] = None,
):
    """
    Отправляет администратору заявку (через токен текущего бота) и
    регистрирует связь для будущего ответа администратора.
    """
    try:
        target_admin_id = None
        if admin_ids:
            target_admin_id = admin_ids[0]
        else:
            target_admin_id = getattr(config, "ADMIN_CHAT_ID", None)

        if not target_admin_id:
            logger.warning("ADMIN_CHAT_ID и admins не заданы — заявка админу не отправлена")
            return

        profile_link = f"tg://user?id={user_id}"

        text = (
            "📩 Новая заявка от клиента\n\n"
            f"👤 {username} (ID: {user_id})\n"
            f"🔗 Профиль: {profile_link}\n"
        )

        contact = user_contacts.get(user_id)
        if contact:
            text += f"📞 Контактный номер: {contact}\n"

        if studio_name:
            text += f"🏢 Студия: {studio_name}\n"

        text += "\n💬 Диалог:\n"
        for msg in history:
            role = "🧍 Клиент" if msg["role"] == "user" else "🤖 Бот"
            content = msg.get("content", "")
            text += f"{role}: {content}\n\n"

        if extra_note:
            text += f"\nℹ️ Доп. информация по заявке:\n{extra_note}\n\n"

        text += (
            "Чтобы ответить клиенту, напишите сообщение в ответ (reply) на это уведомление.\n"
            "Чтобы при необходимости пометить пользователя как клиента, используйте команду /mark_client в ответ на это сообщение.\n"
        )

        token_to_use = bot_token or getattr(config, "TOKEN", None)
        if not token_to_use:
            logger.error("Нет токена для отправки сообщения админу (bot_token и config.TOKEN отсутствуют)")
            return

        payload = {
            "chat_id": target_admin_id,
            "text": text[:4000],
        }

        res = requests.post(
            f"https://api.telegram.org/bot{token_to_use}/sendMessage",
            json=payload,
            timeout=10,
        )
        if res.status_code != 200:
            logger.error(f"Ошибка отправки заявки админу: {res.status_code} {res.text}")
            return

        data = res.json()
        admin_message_id = data.get("result", {}).get("message_id")
        if admin_message_id:
            key = (token_to_use, admin_message_id)
            pending_admin_replies[key] = {
                "client_id": user_id,
                "client_username": username,
                "studio_name": studio_name,
                "contacts_text": contacts_text,
            }
            logger.info(
                "Заявка зарегистрирована для ответа администратора: "
                f"admin_message_id={admin_message_id}, client_id={user_id}, studio={studio_name}"
            )

    except Exception as e:
        logger.exception(f"Ошибка при отправке заявки админу: {e}")


# ======================= Парсинг телефона и ДР =======================

def extract_phone(text: str) -> Optional[str]:
    """Поиск номера телефона в произвольном тексте."""
    if not text:
        return None
    cleaned = (
        text.replace(" ", "")
        .replace("-", "")
        .replace("(", "")
        .replace(")", "")
    )
    m = re.search(r"(\+?\d{6,15})", cleaned)
    if m:
        return m.group(1)
    return None


def extract_birthday(text: str) -> Optional[str]:
    """
    Извлекает день и месяц из текста в формате DD.MM или DD MM.
    Возвращает строку 'DD.MM' либо None.
    """
    if not text:
        return None
    m = re.search(r"\b(\d{1,2})[.\s/-]+(\d{1,2})\b", text)
    if not m:
        return None
    day = int(m.group(1))
    month = int(m.group(2))
    if not (1 <= day <= 31 and 1 <= month <= 12):
        return None
    return f"{day:02d}.{month:02d}"


def save_birthday(user_id: int, username: str, studio_name: str, birthday: str):
    """Сохраняет дату рождения клиента в его карточку."""
    if not studio_name:
        return
    with lock:
        rec = _load_client_rec(studio_name, user_id)
        if rec is None:
            rec = {
                "user_id": user_id,
                "username": username,
                "status": "lead",
            }
        rec["birthday"] = birthday
        _save_client_rec(studio_name, rec)


# ======================= Связка админ ↔ клиент =======================

def get_admin_reply_context(bot_token: str, admin_message_id: int) -> Optional[Dict[str, Any]]:
    """Возвращает контекст по ответу администратора (client_id, studio_name и т.п.)."""
    return pending_admin_replies.get((bot_token, admin_message_id))


def clear_awaiting_admin(client_id: int):
    """Сбрасывает флаг ожидания ответа администратора для клиента."""
    awaiting_admin_reply.discard(client_id)


# ======================= Обработка текстов для админа =======================

def transform_admin_answer(raw_text: str, studio_name: str) -> str:
    """
    Превращает свободный текст администратора в премиальный, структурированный ответ клиенту.
    """
    if not raw_text:
        return (
            "Мы уточнили информацию для Вас. "
            "Если потребуется что-то дополнительно — пожалуйста, дайте знать."
        )

    system_prompt = (
        f"Ты — премиальный администратор тату-студии «{studio_name}».\n"
        "Твоя задача — переписать сообщение администратора в деловом, аккуратном и дружелюбном стиле на «Вы».\n"
        "Требования к ответу:\n"
        "- Пиши от лица студии напрямую, не упоминай «администратор сказал».\n"
        "- Без сленга, без жаргона, без чрезмерных эмоций.\n"
        "- Можно использовать 1–2 нейтральных смайлика, но не обязательно.\n"
        "- Структурируй текст, если он длинный (новые строки, аккуратные формулировки).\n"
        "- В конце мягко предложи клиенту задать дополнительные вопросы при необходимости.\n"
        "Верни только готовый текст ответа клиенту."
    )

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": raw_text},
    ]

    try:
        resp = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=messages,
            max_tokens=300,
            temperature=0.5,
        )
        return resp.choices[0].message.content.strip()
    except Exception as e:
        logger.exception(f"Ошибка transform_admin_answer: {e}")
        return raw_text


def make_broadcast_text(studio_name: str, draft_text: str) -> str:
    """
    Превращает черновик рассылки администратора в аккуратный, живой текст рассылки.
    """
    system_prompt = (
        f"Ты помогаешь администратору тату-студии «{studio_name}» подготовить текст рассылки клиентам.\n"
        "Сделай текст живым, но без лишнего фамильярного юмора, на «Вы».\n"
        "Требования:\n"
        "- Кратко и по делу, 2–5 предложений.\n"
        "- Объясни суть предложения (акция, скидка, новые эскизы и т.п.).\n"
        "- В конце мягко пригласи написать в ответ для записи или уточнения.\n"
        "- Не используй формулировки «это рассылка» или «массовое сообщение».\n"
        "Верни только готовый текст для отправки клиенту."
    )

    try:
        resp = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": draft_text},
            ],
            max_tokens=300,
            temperature=0.7,
        )
        return resp.choices[0].message.content.strip()
    except Exception as e:
        logger.exception(f"Ошибка make_broadcast_text: {e}")
        return draft_text


def make_review_text(studio_name: str, client_experience: str) -> str:
    """
    Генерация короткого человеческого отзыва, без ощущения ИИ.
    """
    system_prompt = (
        f"Составь короткий, естественный отзыв о тату-студии «{studio_name}».\n"
        "Требования:\n"
        "- Пиши от первого лица.\n"
        "- Максимум 3–4 предложения.\n"
        "- Стиль живой, но без сленга и без канцелярита.\n"
        "- Никаких фраз про искусственный интеллект.\n"
        "Верни только текст отзыва."
    )

    try:
        resp = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": client_experience or "Мне всё понравилось."},
            ],
            max_tokens=200,
            temperature=0.7,
        )
        return resp.choices[0].message.content.strip()
    except Exception as e:
        logger.exception(f"Ошибка make_review_text: {e}")
        return (
            "Хожу в эту студию, всё очень понравилось: и отношение, и результат татуировки. "
            "Могу смело рекомендовать."
        )


# ======================= Диалог с администратором =======================

def ask_admin_sync(message_text: str, user_id: int, studio_name: Optional[str] = None) -> str:
    """
    Диалог помощника с администратором (не с клиентом).
    """
    try:
        key = (user_id, studio_name or "studio")

        with lock:
            admin_histories[key].append({"role": "user", "content": message_text})
            history_copy = list(admin_histories[key])

        sys_prompt = build_admin_prompt(studio_name)
        messages = [{"role": "system", "content": sys_prompt}]
        messages.extend(history_copy)

        try:
            resp = client.chat.completions.create(
                model="gpt-4o-mini",
                messages=messages,
                max_tokens=400,
                temperature=0.6,
            )
            reply = resp.choices[0].message.content.strip()
        except Exception as e:
            logger.exception(f"OpenAI error (admin dialog): {e}")
            reply = (
                "Сейчас не удаётся получить ответ от ассистента. "
                "Попробуйте чуть позже."
            )

        with lock:
            admin_histories[key].append({"role": "assistant", "content": reply})

        return reply

    except Exception as e:
        logger.exception(f"Ошибка в ask_admin_sync: {e}")
        return "Произошла ошибка при обработке запроса. Попробуйте позже."


# ======================= Планировщик автокасаний =======================

def _parse_session_datetime(dt_str: str) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(dt_str)
    except Exception:
        return None


def process_scheduled_tasks(
    bot_token: str,
    studio_name: str,
    contacts_text: str,
    config_obj: Dict[str, Any],
):
    """
    Фоновая проверка клиентской базы студии:
    - через 1 день после первого контакта (если нет сеанса и он не клиент) — предложение скидки;
    - через 2 дня после первого контакта — просьба указать дату рождения;
    - в день рождения — поздравление и предложение подарка;
    - за 24 часа до сеанса — напоминание;
    - через 7/14/15 дней после сеанса — вопросы по заживлению и запрос отзыва.
    """
    if not studio_name or not bot_token:
        return

    today = date.today()
    now = datetime.now()

    with lock:
        all_clients = get_clients_by_status(studio_name, status=None)

    contacts = config_obj.get("contacts", {})
    address = contacts.get("address", "")
    reviews_links = config_obj.get("reviews_links", {})

    for rec in all_clients:
        user_id = rec.get("user_id")
        if not user_id:
            continue

        first_contact_str = rec.get("first_contact_date")
        if not first_contact_str:
            continue

        try:
            first_contact = date.fromisoformat(first_contact_str)
        except ValueError:
            continue

        days_since_first = (today - first_contact).days
        status = rec.get("status", "lead")

        # 1) Через день после общения, если записи нет и он не клиент — предложение скидки
        discount_offered = rec.get("discount_offered", False)
        has_session = bool(rec.get("session_datetime"))
        if (
            days_since_first >= 1
            and not discount_offered
            and status != "client"
            and not has_session
        ):
            text = (
                "Нам бы очень хотелось, чтобы Вы стали нашим клиентом.\n"
                "Как насчёт специальных условий и получения скидки на татуировку?"
            )
            payload = {"chat_id": user_id, "text": text}
            try:
                requests.post(
                    f"https://api.telegram.org/bot{bot_token}/sendMessage",
                    json=payload,
                    timeout=10,
                )
                rec["discount_offered"] = True
                update_client_record(studio_name, rec)
            except Exception as e:
                logger.error(f"Не удалось отправить предложение скидки клиенту {user_id}: {e}")

        # 2) Через 2 дня после общения — запрос даты рождения, если ещё нет
        birthday_offer_sent = rec.get("birthday_offer_sent", False)
        if (
            days_since_first >= 2
            and not birthday_offer_sent
            and not rec.get("birthday")
        ):
            text = (
                "Здравствуйте! Хотите получить подарок на день рождения, "
                "а также скидку на тату в свой праздничный день?\n\n"
                "Напишите, пожалуйста, когда Вы родились (день и месяц), "
                "и мы обязательно поздравим Вас и порадуем классным тату со скидкой 🫶"
            )
            payload = {"chat_id": user_id, "text": text}
            try:
                requests.post(
                    f"https://api.telegram.org/bot{bot_token}/sendMessage",
                    json=payload,
                    timeout=10,
                )
                rec["birthday_offer_sent"] = True
                update_client_record(studio_name, rec)
            except Exception as e:
                logger.error(f"Не удалось отправить запрос дня рождения клиенту {user_id}: {e}")

        # 3) Поздравление в день рождения, если есть birthday
        birthday = rec.get("birthday")
        if birthday:
            try:
                day_str, month_str = birthday.split(".")
                b_day = int(day_str)
                b_month = int(month_str)
            except Exception:
                b_day = b_month = None

            if b_day and b_month and today.day == b_day and today.month == b_month:
                year = today.year
                years_done = rec.get("birthday_congrats_years", [])
                if year not in years_done:
                    studio_label = studio_name
                    text = (
                        f"Здравствуйте! Команда тату-студии «{studio_label}» поздравляет Вас с днём рождения 🎉\n\n"
                        "У нас для Вас гарантированный подарок и специальные условия на татуировку.\n"
                        "Если хотите, я могу рассказать подробнее."
                    )
                    payload = {"chat_id": user_id, "text": text}
                    try:
                        requests.post(
                            f"https://api.telegram.org/bot{bot_token}/sendMessage",
                            json=payload,
                            timeout=10,
                        )
                        years_done.append(year)
                        rec["birthday_congrats_years"] = years_done
                        rec["birthday_gift_pending"] = True
                        update_client_record(studio_name, rec)
                    except Exception as e:
                        logger.error(f"Не удалось отправить поздравление с ДР клиенту {user_id}: {e}")

        # 4) Напоминание за 24 часа до сеанса и триггеры после
        session_dt_str = rec.get("session_datetime")
        session_dt = _parse_session_datetime(session_dt_str) if session_dt_str else None

        if session_dt:
            reminder_sent = rec.get("session_reminder_sent", False)
            delta = session_dt - now
            if 0 < delta.total_seconds() <= 24 * 3600 and not reminder_sent:
                base_text = "Напоминаем, что завтра у Вас запланирован сеанс татуировки"
                if address:
                    base_text += f" в нашей студии по адресу: {address}."
                else:
                    base_text += "."
                base_text += "\n\nЕсли потребуется скорректировать время — пожалуйста, заранее дайте знать здесь."

                payload = {"chat_id": user_id, "text": base_text}
                try:
                    requests.post(
                        f"https://api.telegram.org/bot{bot_token}/sendMessage",
                        json=payload,
                        timeout=10,
                    )
                    rec["session_reminder_sent"] = True
                    update_client_record(studio_name, rec)
                except Exception as e:
                    logger.error(f"Не удалось отправить напоминание о сеансе клиенту {user_id}: {e}")

            days_after = (today - session_dt.date()).days

            # 7 дней после сеанса — как заживление
            healing_7_sent = rec.get("healing_7_sent", False)
            if days_after >= 7 and not healing_7_sent:
                text = (
                    "Здравствуйте! Хотим узнать, как проходит заживление татуировки.\n"
                    "Если появились вопросы или потребуется консультация — с удовольствием подскажем."
                )
                payload = {"chat_id": user_id, "text": text}
                try:
                    requests.post(
                        f"https://api.telegram.org/bot{bot_token}/sendMessage",
                        json=payload,
                        timeout=10,
                    )
                    rec["healing_7_sent"] = True
                    update_client_record(studio_name, rec)
                except Exception as e:
                    logger.error(f"Не удалось отправить сообщение о заживлении (7 дней) клиенту {user_id}: {e}")

            # 14 дней после сеанса — попросить фото
            healing_14_sent = rec.get("healing_14_sent", False)
            if days_after >= 14 and not healing_14_sent:
                text = (
                    "Как завершился процесс заживления татуировки? Всё ли комфортно?\n"
                    "Если есть возможность, пожалуйста, пришлите фото зажившей работы — я передам его мастеру."
                )
                payload = {"chat_id": user_id, "text": text}
                try:
                    requests.post(
                        f"https://api.telegram.org/bot{bot_token}/sendMessage",
                        json=payload,
                        timeout=10,
                    )
                    rec["healing_14_sent"] = True
                    rec["awaiting_healed_photo"] = True
                    update_client_record(studio_name, rec)
                except Exception as e:
                    logger.error(f"Не удалось отправить запрос фото (14 дней) клиенту {user_id}: {e}")

            # 15 дней после сеанса — попросить отзыв
            review_15_sent = rec.get("review_15_sent", False)
            if days_after >= 15 and not review_15_sent:
                text = (
                    "Нам очень важно, чтобы Вы остались довольны и результатом, и самим процессом.\n"
                    "Если Вам всё понравилось, могли бы Вы оставить небольшой отзыв о нашей студии?\n"
                    "Если хотите, я могу помочь сформулировать текст — будет достаточно пары фраз от Вас."
                )
                payload = {"chat_id": user_id, "text": text}
                try:
                    requests.post(
                        f"https://api.telegram.org/bot{bot_token}/sendMessage",
                        json=payload,
                        timeout=10,
                    )
                    rec["review_15_sent"] = True
                    rec["review_request_sent"] = True
                    update_client_record(studio_name, rec)
                except Exception as e:
                    logger.error(f"Не удалось отправить запрос отзыва (15 дней) клиенту {user_id}: {e}")


# ======================= Основная функция для клиента =======================

def ask_gpt_sync(
    message_text: str,
    user_id: int,
    username: str = "Пользователь",
    bot_token: Optional[str] = None,
    studio_name: Optional[str] = None,
    contacts_text: Optional[str] = None,
    admin_ids: Optional[List[int]] = None,
    reviews_links: Optional[Dict[str, str]] = None,
) -> str:
    """
    Основная функция общения с GPT для клиента.
    """
    try:
        text_lower = (message_text or "").lower()

        # Расширенный триггер на намерение записи
        booking_keywords = [
            "запис", "сеанс", "консультац", "хочу прийти", "хочу подойти",
            "можно на", "можно в", "хочу на", "когда можно", "когда свободно",
            "есть время", "есть свободн", "во сколько",
            "на понедельник", "на вторник", "на среду", "на четверг",
            "на пятницу", "на субботу", "на воскресенье",
            "на выходных", "в выходные", "в любые выходные",
            "в будни", "в любые будни",
            "в этом месяце", "в следующем месяце", "в следующем", "в ближайшем месяце",
            "в начале месяца", "в конце месяца",
            "в первые числа", "в последние числа",
            "в начале недели", "в конце недели",
            "в январе", "в феврале", "в марте", "в апреле", "в мае",
            "в июне", "в июле", "в августе", "в сентябре",
            "в октябре", "в ноябре", "в декабре",
            "в этом году", "в начале года", "в конце года",
            "летом", "осенью", "зимой", "весной",
            "на праздники", "в праздники", "на майские", "на новогодние",
            "после праздников", "после майских",
        ]
        is_booking_intent = any(k in text_lower for k in booking_keywords)

        # Сохраняем сообщение в память
        with lock:
            user_histories[user_id].append({"role": "user", "content": message_text})
            history_copy = list(user_histories[user_id])

        # Обновляем/создаём карточку клиента
        rec: Optional[Dict[str, Any]] = None
        if studio_name:
            rec = _ensure_client_record(studio_name, user_id, username)
            # Попробуем вытащить дату рождения
            birthday = extract_birthday(message_text)
            if birthday:
                save_birthday(user_id, username, studio_name, birthday)
                if rec is not None:
                    rec["birthday"] = birthday
                    update_client_record(studio_name, rec)
        # Если человек явно хочет записаться/назначить время —
        # сразу отправляем заявку админу, даже если телефона ещё нет
        if (
            is_booking_intent
            and studio_name
            and bot_token
            and admin_ids
            and user_id not in awaiting_admin_reply
        ):
            awaiting_admin_reply.add(user_id)

            threading.Thread(
                target=send_to_admin,
                args=(
                    user_id,
                    username,
                    history_copy,
                    bot_token,
                    studio_name,
                    contacts_text,
                    admin_ids,
                    "Клиент интересуется записью/консультацией, телефон пока не указан.",
                ),
                daemon=True,
            ).start()

        # Парсим телефон
        phone = extract_phone(message_text)
        if phone:
            user_contacts[user_id] = phone

            if studio_name:
                register_lead(user_id, username, phone, studio_name)

            awaiting_admin_reply.add(user_id)

            threading.Thread(
                target=send_to_admin,
                args=(user_id, username, history_copy, bot_token, studio_name, contacts_text, admin_ids),
                daemon=True,
            ).start()

            with lock:
                user_histories[user_id].append(
                    {
                        "role": "assistant",
                        "content": (
                            "Спасибо — получил Ваш номер. "
                            "Передаю информацию мастеру и уточняю возможные даты."
                        ),
                    }
                )

            return (
                "Благодарю, номер получил.\n"
                "Сейчас передаю информацию мастеру и уточняю ближайшее свободное время. "
                "Как только будет подтверждение — сразу сообщу Вам."
            )

        # Обработка ответов на автотриггеры (скидка, подарок на ДР, отзыв)
        positive_keywords = ["да", "конечно", "хочу", "интересно", "давай", "будет хорошо", "с удовольствием"]
        negative_keywords = ["нет", "не хочу", "не интересно", "неинтересно", "потом", "не сейчас"]

        def is_positive(text: str) -> bool:
            tl = text.lower()
            if any(w in tl for w in negative_keywords):
                return False
            return any(w in tl for w in positive_keywords)

        if studio_name and rec:
            # Ответ на предложение скидки
            if rec.get("discount_offered") and not rec.get("discount_accepted") and is_positive(message_text):
                rec["discount_accepted"] = True
                update_client_record(studio_name, rec)

                awaiting_admin_reply.add(user_id)
                threading.Thread(
                    target=send_to_admin,
                    args=(
                        user_id,
                        username,
                        history_copy,
                        bot_token,
                        studio_name,
                        contacts_text,
                        admin_ids,
                        "Клиент положительно отреагировал на предложение скидки и готов воспользоваться спец-условиями.",
                    ),
                    daemon=True,
                ).start()

                with lock:
                    user_histories[user_id].append(
                        {
                            "role": "assistant",
                            "content": (
                                "Благодарю за ответ. Передаю информацию администратору, "
                                "он свяжется с Вами и предложит удобные варианты."
                            ),
                        }
                    )

                return (
                    "Благодарю за ответ.\n"
                    "Передаю информацию администратору — он свяжется с Вами, "
                    "чтобы предложить удобные дату и время с учётом спец-условий."
                )

            # Ответ на предложение подарка на ДР
            if rec.get("birthday_gift_pending") and is_positive(message_text):
                rec["birthday_gift_pending"] = False
                update_client_record(studio_name, rec)

                awaiting_admin_reply.add(user_id)
                threading.Thread(
                    target=send_to_admin,
                    args=(
                        user_id,
                        username,
                        history_copy,
                        bot_token,
                        studio_name,
                        contacts_text,
                        admin_ids,
                        "Клиент заинтересован в получении подарка/скидки к дню рождения, просьба связаться и рассказать детали.",
                    ),
                    daemon=True,
                ).start()

                with lock:
                    user_histories[user_id].append(
                        {
                            "role": "assistant",
                            "content": (
                                "Благодарю, передаю Ваш запрос администратору. "
                                "Он свяжется с Вами и расскажет подробности по подарку и условиям."
                            ),
                        }
                    )

                return (
                    "Отлично, благодарю за ответ.\n"
                    "Передаю информацию администратору — он свяжется с Вами, "
                    "чтобы рассказать подробнее про подарок и условия для татуировки."
                )

            # Ответ на запрос отзыва
            if rec.get("review_request_sent") and not rec.get("review_done") and is_positive(message_text):
                client_experience = message_text
                review_text = make_review_text(studio_name or "Тату-студия", client_experience)

                rec["review_done"] = True
                update_client_record(studio_name, rec)

                links_part = ""
                if reviews_links:
                    lines = []
                    y_link = reviews_links.get("yandex")
                    g_link = reviews_links.get("2gis")
                    vk_link = reviews_links.get("vk")
                    if y_link:
                        lines.append(f"— Яндекс Карты: {y_link}")
                    if g_link:
                        lines.append(f"— 2ГИС: {g_link}")
                    if vk_link:
                        lines.append(f"— ВКонтакте: {vk_link}")
                    if lines:
                        links_part = "\n\nГде можно оставить отзыв:\n" + "\n".join(lines)

                with lock:
                    user_histories[user_id].append(
                        {
                            "role": "assistant",
                            "content": review_text,
                        }
                    )

                return (
                    "Спасибо, что готовы поделиться впечатлениями 🙏\n\n"
                    "Ниже — пример текста отзыва, который Вы можете использовать или немного подправить:\n\n"
                    f"{review_text}"
                    f"{links_part}\n\n"
                    "Если есть возможность, будет здорово, если Вы добавите к отзыву фото работы — "
                    "это очень помогает другим клиентам с выбором."
                )

        # Если уже ждём ответа администратора — даём сервисный ответ
        if user_id in awaiting_admin_reply:
            with lock:
                user_histories[user_id].append(
                    {
                        "role": "assistant",
                        "content": (
                            "Сейчас уточняю информацию у мастера. "
                            "Как только будет ответ — сразу вернусь к Вам."
                        ),
                    }
                )
            return (
                "Сейчас уточняю информацию у мастера по Вашей записи.\n"
                "Как только получу ответ — сразу вернусь к Вам с предложением по времени."
            )

        # Обычное общение через GPT
        sys_prompt = build_system_prompt(studio_name or "Тату-студия", contacts_text or "")

        messages = [{"role": "system", "content": sys_prompt}]
        for m in history_copy:
            messages.append({"role": m["role"], "content": m["content"]})

        try:
            response = client.chat.completions.create(
                model="gpt-4o-mini",
                messages=messages,
                max_tokens=260,  # чуть короче, чтобы ответы не были слишком длинными
                temperature=0.6,
            )
            reply = response.choices[0].message.content.strip()
        except Exception as e:
            logger.exception(f"OpenAI error: {e}")
            reply = (
                "Сейчас не удаётся получить ответ от ассистента. "
                "Пожалуйста, попробуйте чуть позже либо свяжитесь со студией по контактному номеру."
            )

        lower_reply = reply.lower()
        if (
            user_id not in user_contacts
            and (
                is_booking_intent
                or any(word in lower_reply for word in ["записать", "запись", "сеанс", "консультац"])
            )
        ):
            reply += (
                "\n\nДля закрепления предварительной записи потребуется Ваш контактный номер телефона, "
                "чтобы администратор мог связаться с Вами и согласовать удобное время."
            )

        with lock:
            user_histories[user_id].append({"role": "assistant", "content": reply})

        return reply

    except Exception as e:
        logger.exception(f"Ошибка GPT: {e}")
        return (
            "Извините, сейчас возникла техническая сложность с обработкой запроса.\n"
            "Пожалуйста, попробуйте повторить сообщение чуть позже "
            "или свяжитесь со студией по указанным контактам."
        )

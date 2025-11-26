import os
import json
import time
import logging
from datetime import datetime, timedelta

from gpt_chat import process_scheduled_tasks, get_studio_slug

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - SCHEDULER - %(levelname)s - %(message)s",
    handlers=[
        logging.FileHandler("scheduler.log", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)

CONFIG_DIR = "bots_config"


def load_bot_configs():
    configs = []
    if not os.path.exists(CONFIG_DIR):
        logging.warning("Папка bots_config не найдена")
        return configs

    for file in os.listdir(CONFIG_DIR):
        if file.endswith(".json"):
            path = os.path.join(CONFIG_DIR, file)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                    configs.append(cfg)
            except json.JSONDecodeError:
                logging.error(f"Ошибка чтения файла конфига: {file}")
    return configs


def format_contacts(config_obj):
    lines = []
    contacts = config_obj.get("contacts", {})

    phone = contacts.get("phone")
    address = contacts.get("address")
    instagram = contacts.get("instagram")
    vk = contacts.get("vk")
    tg = contacts.get("telegram")

    if phone:
        lines.append(f"📞 Телефон: {phone}")
    if address:
        lines.append(f"📍 Адрес: {address}")
    if instagram:
        lines.append(f"📸 Instagram: {instagram}")
    if vk:
        lines.append(f"🖤 VK: {vk}")
    if tg:
        lines.append(f"✈️ Telegram: {tg}")

    return "\n".join(lines)


def cleanup_old_healed_photos(days: int = 30):
    base_dir = "healed_photos"
    if not os.path.exists(base_dir):
        return

    now = datetime.now()
    removed = 0

    for root, dirs, files in os.walk(base_dir):
        for fname in files:
            fpath = os.path.join(root, fname)
            try:
                mtime = datetime.fromtimestamp(os.path.getmtime(fpath))
                if now - mtime > timedelta(days=days):
                    os.remove(fpath)
                    removed += 1
            except Exception as e:
                logging.error(f"Ошибка при удалении старого файла {fpath}: {e}")

    if removed:
        logging.info(f"Удалено старых healed-фото: {removed}")


def main_loop():
    while True:
        try:
            configs = load_bot_configs()
            if not configs:
                logging.info("Нет конфигов студий, ожидание...")
            else:
                for cfg in configs:
                    studio_name = cfg.get("studio_name", "Студия")
                    bot_token = cfg.get("bot_token")
                    if not bot_token:
                        continue
                    contacts_text = format_contacts(cfg)
                    try:
                        process_scheduled_tasks(bot_token, studio_name, contacts_text, cfg)
                    except Exception as e:
                        logging.error(f"Ошибка process_scheduled_tasks для студии {studio_name}: {e}")

                cleanup_old_healed_photos(days=30)

        except Exception as e:
            logging.error(f"Ошибка в основном цикле планировщика: {e}")

        # Проверка каждый час
        time.sleep(3600)


if __name__ == "__main__":
    logging.info("Запуск планировщика автокасаний и чистки healed-фото...")
    main_loop()

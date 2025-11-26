import os
import json
import threading
import logging
import aiohttp
from datetime import datetime

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
    ContextTypes,
)

import config
from gpt_chat import (
    ask_gpt_sync,
    transform_admin_answer,
    get_admin_reply_context,
    clear_awaiting_admin,
    get_clients_by_status,
    set_client_status,
    ask_admin_sync,
    generate_admin_image,
    process_scheduled_tasks,
    set_session_for_client,
    get_client_record,
    update_client_record,
    make_broadcast_text,
    get_studio_slug,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[
        logging.FileHandler("bots.log", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)

CONFIG_DIR = "bots_config"


# === Загрузка конфигов студий ===
def load_bot_configs():
    configs = []
    if not os.path.exists(CONFIG_DIR):
        os.makedirs(CONFIG_DIR)
        logging.warning("⚠️ Папка bots_config создана, добавь туда JSON-файлы!")
        return []

    for file in os.listdir(CONFIG_DIR):
        if file.endswith(".json"):
            path = os.path.join(CONFIG_DIR, file)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                    configs.append(cfg)
            except json.JSONDecodeError:
                logging.error(f"Ошибка чтения файла: {file}")
    return configs


# === Формирование блока контактов ===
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


def _is_admin_chat(chat_id: int, admin_ids) -> bool:
    return admin_ids and chat_id in admin_ids


# === Запуск отдельного Telegram-бота ===
def run_single_bot(config_obj):
    studio_name = config_obj.get("studio_name", "Безымянный бот")
    token = config_obj.get("bot_token")

    if not token or ":" not in token:
        logging.warning(f"⚠️ Пропуск {studio_name}: некорректный токен ({token})")
        return

    # Админы для конкретной студии
    admin_ids = config_obj.get("admins", [])
    if not admin_ids:
        fallback_admin = getattr(config, "ADMIN_CHAT_ID", None)
        if fallback_admin:
            admin_ids = [fallback_admin]

    greeting = config_obj.get(
        "greeting",
        (
            "Здравствуйте! Рады приветствовать Вас.\n"
            "Благодарим за обращение в нашу студию.\n"
            "Пожалуйста, уточните, какой запрос Вас интересует на данный момент:\n"
            "— расчёт стоимости татуировки,\n"
            "— консультация,\n"
            "— подбор эскиза,\n"
            "— либо запись к мастеру.\n\n"
            "Мы внимательно изучим Ваш запрос и предложим Вам наиболее качественное и удобное решение."
        ),
    )
    help_text = config_obj.get(
        "help",
        (
            "Я помогу Вам с записью на татуировку, консультацией и подбором эскиза.\n"
            "Просто опишите Ваш запрос."
        ),
    )

    yandex_cfg = config_obj.get("yandex", {})
    org_id = yandex_cfg.get("org_id")
    api_key = yandex_cfg.get("api_key")

    reviews_links = config_obj.get("reviews_links", {})

    contacts_text = format_contacts(config_obj)

    try:
        app = ApplicationBuilder().token(token).build()
    except Exception as e:
        logging.error(f"❌ Ошибка инициализации {studio_name}: {e}")
        return

    # === Команды пользователя ===

    async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
        text = f"{greeting}\n\n{contacts_text}"
        await update.message.reply_text(text)

    async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_text(help_text)

    async def get_reviews(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not org_id or not api_key:
            await update.message.reply_text("⚠️ Отзывы недоступны: не настроен Yandex API.")
            return

        url = f"https://business-api.yandex.ru/v1/org/{org_id}/reviews"

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    url, headers={"Authorization": f"Api-Key {api_key}"}
                ) as resp:
                    if resp.status != 200:
                        await update.message.reply_text("Не удалось получить отзывы 😞")
                        return

                    data = await resp.json()
                    reviews = data.get("result", {}).get("reviews", [])
                    if not reviews:
                        await update.message.reply_text("Пока нет отзывов 😌")
                        return

                    reply = "📝 Последние отзывы:\n\n"
                    for r in reviews[:3]:
                        author = r.get("author", {}).get("name", "Аноним")
                        text_r = r.get("text", "")
                        rating = r.get("rating", "—")
                        reply += f"⭐ {rating}/5 — {author}\n{text_r}\n\n"

                    await update.message.reply_text(reply.strip())

        except Exception as e:
            logging.error(f"Ошибка при получении отзывов: {e}", exc_info=True)
            await update.message.reply_text("Ошибка при запросе отзывов 😔")

    async def leave_review(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not org_id:
            await update.message.reply_text("⚠️ Отзывы не настроены (нет org_id).")
            return

        review_link = f"https://yandex.ru/maps/org/{org_id}/reviews"
        text = f"🙏 Мы будем благодарны за отзыв!\nПерейдите по ссылке:\n{review_link}"
        await update.message.reply_text(text)

    # === Клиентские обработчики ===

    async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = update.effective_chat.id
        if _is_admin_chat(chat_id, admin_ids):
            return

        user_id = update.effective_user.id
        username = update.effective_user.full_name or f"id {user_id}"
        text = update.message.text.strip() if update.message.text else ""

        logging.info(f"💬 [{studio_name}] Пользователь {user_id}: {text}")

        from asyncio import to_thread

        try:
            gpt_response = await to_thread(
                ask_gpt_sync,
                text,
                user_id,
                username,
                token,
                studio_name,
                contacts_text,
                admin_ids,
                reviews_links,
            )

            if any(
                word in text.lower()
                for word in ["соц", "inst", "vk", "вк", "instagram", "телеграм"]
            ):
                gpt_response += f"\n\n📱 Контакты студии:\n{contacts_text}"

            await update.message.reply_text(gpt_response)

        except Exception as e:
            logging.error(f"Ошибка GPT: {e}", exc_info=True)
            await update.message.reply_text("Произошла ошибка, попробуйте позже 🙏")

    async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = update.effective_chat.id
        if _is_admin_chat(chat_id, admin_ids):
            return

        user_id = update.effective_user.id
        username = update.effective_user.full_name or f"id {user_id}"
        photo = update.message.photo[-1]
        file = await photo.get_file()

        # Проверяем, ждём ли от этого клиента фото зажившей работы
        rec = get_client_record(studio_name, user_id)

        # Путь для обычных фото
        os.makedirs("user_photos", exist_ok=True)
        base_path = f"user_photos/{user_id}_{photo.file_unique_id}.jpg"
        await file.download_to_drive(base_path)

        logging.info(f"📸 [{studio_name}] Фото клиента сохранено: {base_path}")

        # Если это ожидаемое зажившее фото
        if rec and rec.get("awaiting_healed_photo"):
            slug = get_studio_slug(studio_name)
            healed_dir = os.path.join("healed_photos", slug)
            os.makedirs(healed_dir, exist_ok=True)
            healed_path = os.path.join(
                healed_dir,
                f"{user_id}_{photo.file_unique_id}.jpg",
            )
            # просто копируем файл
            try:
                with open(base_path, "rb") as src, open(healed_path, "wb") as dst:
                    dst.write(src.read())
            except Exception as e:
                logging.error(f"Ошибка копирования healed-фото: {e}", exc_info=True)

            rec["awaiting_healed_photo"] = False
            rec["last_healed_photo_path"] = healed_path
            update_client_record(studio_name, rec)

            # Пересылаем фото всем администраторам
            caption = (
                f"📷 Клиент прислал фото зажившей работы.\n"
                f"Студия: {studio_name}\n"
                f"ID клиента: {user_id}\n"
                f"Имя: {username}"
            )
            try:
                with open(healed_path, "rb") as img:
                    for adm in admin_ids or []:
                        try:
                            await context.bot.send_photo(
                                chat_id=adm,
                                photo=img,
                                caption=caption,
                            )
                            img.seek(0)
                        except Exception as e:
                            logging.error(f"Не удалось отправить healed-фото админу {adm}: {e}")
            except Exception as e:
                logging.error(f"Ошибка при открытии healed-фото: {e}", exc_info=True)

            await update.message.reply_text(
                "Спасибо, фото получил 🙏 Передам его мастеру. "
                "Если появятся вопросы по уходу или захочется обсудить следующую идею — обязательно пишите."
            )
            return

        # Обычное поведение для фото (эскизы и т.п.)
        gpt_message = (
            "Пользователь прислал фото татуировки или эскиза. "
            "Уточните вежливо, что бы он хотел исполнить, на какую часть тела, "
            "и попросите при необходимости прислать дополнительные примеры работ или эскизы."
        )

        from asyncio import to_thread

        try:
            gpt_response = await to_thread(
                ask_gpt_sync,
                gpt_message,
                user_id,
                username,
                token,
                studio_name,
                contacts_text,
                admin_ids,
                reviews_links,
            )
            await update.message.reply_text(gpt_response)
        except Exception as e:
            logging.error(f"Ошибка при обработке фото: {e}", exc_info=True)
            await update.message.reply_text("Не удалось обработать фото 🙏")

    # === Админские функции ===

    async def admin_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_admin_chat(update.effective_chat.id, admin_ids):
            return

        keyboard = [
            [
                InlineKeyboardButton("📣 Рассылка", callback_data="admin_broadcast"),
                InlineKeyboardButton("🎨 Генерация фото", callback_data="admin_gen_image"),
            ],
            [
                InlineKeyboardButton("👥 Лиды", callback_data="admin_leads"),
                InlineKeyboardButton("✅ Клиенты", callback_data="admin_clients"),
            ],
            [
                InlineKeyboardButton("📊 Статистика", callback_data="admin_stats"),
            ],
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)

        text = (
            f"📋 Меню администратора студии «{studio_name}»\n\n"
            "Основные команды:\n"
            "— /broadcast — подготовить и отправить рассылку по базе.\n"
            "— /promo_leads — напомнить лидам, которые оставили номер.\n"
            "— /promo_birthday — поздравительная рассылка по клиентам.\n"
            "— /gen_image — сгенерировать креативное изображение.\n"
            "— /mark_client — пометить пользователя как клиента.\n"
            "— /set_session — отметить дату сеанса.\n"
            "— /stats — краткая статистика по базе.\n\n"
            "Чтобы ответить на заявку, напишите сообщение-ответ (reply) на уведомление с заявкой."
        )
        await update.message.reply_text(text, reply_markup=reply_markup)

    async def admin_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        await query.answer()
        chat_id = query.message.chat_id
        if not _is_admin_chat(chat_id, admin_ids):
            return

        data = query.data
        if data == "admin_broadcast":
            await query.message.reply_text(
                "Для рассылки используйте команду:\n"
                "/broadcast текст_черновика\n\n"
                "Либо пришлите фото с подписью, а затем в ответ (reply) используйте /broadcast — "
                "бот подготовит текст и отправит рассылку клиентам."
            )
        elif data == "admin_gen_image":
            await query.message.reply_text(
                "Для генерации изображения используйте:\n"
                "/gen_image тема_картинки\n\n"
                "Например:\n"
                "/gen_image волк в графике для татуировки на предплечье."
            )
        elif data == "admin_leads":
            leads = get_clients_by_status(studio_name, status="lead")
            count = len(leads)
            await query.message.reply_text(f"В базе сейчас {count} лид(ов) по студии «{studio_name}».")
        elif data == "admin_clients":
            clients = get_clients_by_status(studio_name, status="client")
            count = len(clients)
            await query.message.reply_text(f"В базе сейчас {count} активных клиент(ов) по студии «{studio_name}».")
        elif data == "admin_stats":
            leads = get_clients_by_status(studio_name, status="lead")
            clients = get_clients_by_status(studio_name, status="client")
            all_clients = get_clients_by_status(studio_name, status=None)
            total = len(all_clients)
            birthdays = sum(1 for c in all_clients if c.get("birthday"))
            with_sessions = sum(1 for c in all_clients if c.get("session_datetime"))
            txt = (
                f"📊 Статистика студии «{studio_name}»:\n\n"
                f"Всего записей в базе: {total}\n"
                f"Лиды: {len(leads)}\n"
                f"Клиенты: {len(clients)}\n"
                f"Есть указанный день рождения: {birthdays}\n"
                f"Есть запланированные/прошедшие сеансы: {with_sessions}\n"
            )
            await query.message.reply_text(txt)

    async def admin_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_admin_chat(update.effective_chat.id, admin_ids):
            return
        if not update.message.reply_to_message:
            return

        reply_to_id = update.message.reply_to_message.message_id
        ctx = get_admin_reply_context(token, reply_to_id)
        if not ctx:
            return

        client_id = ctx["client_id"]
        studio = ctx.get("studio_name") or studio_name
        raw_text = update.message.text or ""

        logging.info(
            f"Администратор отвечает клиенту {client_id} (студия {studio}) через бота {studio_name}"
        )

        from asyncio import to_thread

        refined = await to_thread(transform_admin_answer, raw_text, studio)
        final_text = (
            f"{refined}\n\n"
            "Если потребуется что-либо уточнить или скорректировать — пожалуйста, напишите здесь, "
            "и мы с удовольствием поможем."
        )

        try:
            await context.bot.send_message(chat_id=client_id, text=final_text)
            clear_awaiting_admin(client_id)
        except Exception as e:
            logging.error(f"Не удалось отправить ответ клиенту {client_id}: {e}", exc_info=True)

    async def admin_assistant(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_admin_chat(update.effective_chat.id, admin_ids):
            return
        if update.message.reply_to_message:
            return

        text = update.message.text.strip() if update.message.text else ""
        if not text:
            return

        from asyncio import to_thread

        reply = await to_thread(ask_admin_sync, text, update.effective_chat.id, studio_name)
        await update.message.reply_text(reply)

    async def admin_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_admin_chat(update.effective_chat.id, admin_ids):
            return

        photo = update.message.photo[-1]
        file = await photo.get_file()

        os.makedirs("admin_photos", exist_ok=True)
        path = f"admin_photos/{(token or 'bot').split(':')[0]}_{photo.file_unique_id}.jpg"
        await file.download_to_drive(path)

        logging.info(f"📸 [{studio_name}] Фото от администратора сохранено: {path}")

        text = (
            "Фотографию сохранил. Она не будет автоматически отправлена клиентам.\n"
            "При необходимости Вы можете самостоятельно переслать её нужному клиенту "
            "или использовать в материалах студии и рассылках."
        )
        await update.message.reply_text(text)

    async def promo_leads(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_admin_chat(update.effective_chat.id, admin_ids):
            return

        leads = get_clients_by_status(studio_name, status="lead")
        if not leads:
            await update.message.reply_text("В базе нет лидов для данной студии.")
            return

        text_to_send = (
            f"Здравствуйте! Ранее Вы обращались в тату-студию «{studio_name}».\n\n"
            "Сейчас у нас действует специальное предложение для новых клиентов. "
            "Если Вам актуально обсудить идею татуировки или записаться на консультацию, "
            "просто ответьте на это сообщение — администратор свяжется с Вами и подберёт удобное время."
        )

        sent = 0
        for rec in leads:
            uid = rec.get("user_id")
            if not uid:
                continue
            try:
                await context.bot.send_message(chat_id=uid, text=text_to_send)
                sent += 1
            except Exception as e:
                logging.error(f"Не удалось отправить промо лиду {uid}: {e}", exc_info=True)

        await update.message.reply_text(f"Рассылка по лидам завершена. Отправлено: {sent} сообщений.")

    async def promo_birthday(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_admin_chat(update.effective_chat.id, admin_ids):
            return

        clients = get_clients_by_status(studio_name, status="client")
        if not clients:
            await update.message.reply_text("В базе нет клиентов для поздравительной рассылки.")
            return

        text_to_send = (
            f"Здравствуйте! Команда тату-студии «{studio_name}» поздравляет Вас и желает всего самого лучшего 🎉\n\n"
            "В честь этого мы подготовили для Вас специальное предложение. "
            "Если хотите узнать подробности — просто нажмите «Ответить» и напишите «Уточнить», "
            "администратор свяжется с Вами и расскажет детали."
        )

        sent = 0
        for rec in clients:
            uid = rec.get("user_id")
            if not uid:
                continue
            try:
                await context.bot.send_message(chat_id=uid, text=text_to_send)
                sent += 1
            except Exception as e:
                logging.error(f"Не удалось отправить поздравление клиенту {uid}: {e}", exc_info=True)

        await update.message.reply_text(
            f"Поздравительная рассылка завершена. Отправлено: {sent} сообщений."
        )

    async def mark_client(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_admin_chat(update.effective_chat.id, admin_ids):
            return

        target_user_id = None

        if update.message.reply_to_message:
            reply_to_id = update.message.reply_to_message.message_id
            ctx = get_admin_reply_context(token, reply_to_id)
            if ctx:
                target_user_id = ctx.get("client_id")

        if not target_user_id and context.args:
            try:
                target_user_id = int(context.args[0])
            except ValueError:
                pass

        if not target_user_id:
            await update.message.reply_text(
                "Не удалось определить, какого пользователя пометить как клиента.\n"
                "Используйте команду в ответ (reply) на сообщение с заявкой или передайте ID: /mark_client 123456789"
            )
            return

        set_client_status(target_user_id, studio_name, "client")
        await update.message.reply_text(
            f"Пользователь с ID {target_user_id} помечен как клиент студии «{studio_name}»."
        )

    async def gen_image(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_admin_chat(update.effective_chat.id, admin_ids):
            return

        prompt = " ".join(context.args).strip() if context.args else ""
        if not prompt:
            await update.message.reply_text(
                "Пожалуйста, укажите тему изображения после команды, например:\n"
                "/gen_image волк в графике для татуировки на предплечье"
            )
            return

        from asyncio import to_thread

        ok, info, image_path = await to_thread(
            generate_admin_image,
            prompt,
            token,
            studio_name,
        )

        if not ok or not image_path:
            await update.message.reply_text(info)
            return

        try:
            with open(image_path, "rb") as img_file:
                await context.bot.send_photo(
                    chat_id=update.effective_chat.id,
                    photo=img_file,
                    caption=info,
                )
        except Exception as e:
            logging.error(f"Не удалось отправить сгенерированное изображение админу: {e}", exc_info=True)
            await update.message.reply_text(
                "Изображение сгенерировано, но не удалось отправить файл. Проверьте логи на сервере."
            )

    async def broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """
        /broadcast [текст] — рассылка по всей базе.
        Варианты:
        - /broadcast текст_черновика
        - /broadcast (в ответ на сообщение с текстом/фото)
        """
        if not _is_admin_chat(update.effective_chat.id, admin_ids):
            return

        base_text = " ".join(context.args).strip() if context.args else ""
        photo_file = None

        # Если команда используется в ответ на сообщение
        if update.message.reply_to_message:
            reply = update.message.reply_to_message
            if reply.photo:
                photo = reply.photo[-1]
                photo_file = await photo.get_file()
            if reply.caption and not base_text:
                base_text = reply.caption.strip()

        if not base_text:
            await update.message.reply_text(
                "Пожалуйста, укажите текст рассылки после команды или используйте её в ответ "
                "на сообщение с текстом/фото."
            )
            return

        from asyncio import to_thread

        pretty_text = await to_thread(make_broadcast_text, studio_name, base_text)

        # Предпросмотр
        preview = "Вот как будет выглядеть текст рассылки:\n\n" + pretty_text
        await update.message.reply_text(preview)

        # Отправляем
        all_clients = get_clients_by_status(studio_name, status=None)
        sent = 0

        for rec in all_clients:
            uid = rec.get("user_id")
            if not uid:
                continue
            try:
                if photo_file:
                    # Для каждого клиента нужно заново открыть файл
                    with open(photo_file.file_path, "rb") as img:
                        await context.bot.send_photo(
                            chat_id=uid,
                            photo=img,
                            caption=pretty_text,
                        )
                else:
                    await context.bot.send_message(chat_id=uid, text=pretty_text)
                sent += 1
            except Exception as e:
                logging.error(f"Не удалось отправить рассылку клиенту {uid}: {e}", exc_info=True)

        await update.message.reply_text(f"Рассылка завершена. Отправлено: {sent} сообщений.")

    async def set_session(update: Update, context: ContextTypes.DEFAULT_TYPE):
        """
        /set_session user_id YYYY-MM-DD [HH:MM]
        Либо в ответ (reply) на сообщение-заявку: /set_session YYYY-MM-DD [HH:MM]
        """
        if not _is_admin_chat(update.effective_chat.id, admin_ids):
            return

        args = list(context.args)
        target_user_id = None
        dt_part = None

        if update.message.reply_to_message:
            reply_to_id = update.message.reply_to_message.message_id
            ctx = get_admin_reply_context(token, reply_to_id)
            if ctx:
                target_user_id = ctx.get("client_id")

        try:
            if target_user_id is None:
                if len(args) < 2:
                    await update.message.reply_text(
                        "Формат:\n"
                        "/set_session user_id YYYY-MM-DD [HH:MM]\n"
                        "Или используйте команду в ответ на заявку:\n"
                        "/set_session YYYY-MM-DD [HH:MM]"
                    )
                    return
                target_user_id = int(args[0])
                dt_part = " ".join(args[1:]).strip()
            else:
                if not args:
                    await update.message.reply_text(
                        "Укажите дату (и, при необходимости, время) после команды, например:\n"
                        "/set_session 2025-02-21 15:00"
                    )
                    return
                dt_part = " ".join(args).strip()
        except ValueError:
            await update.message.reply_text("Не удалось разобрать ID пользователя. Проверьте формат.")
            return

        if not dt_part:
            await update.message.reply_text("Пожалуйста, укажите дату сеанса.")
            return

        dt_obj = None
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                dt_obj = datetime.strptime(dt_part, fmt)
                break
            except ValueError:
                continue

        if not dt_obj:
            await update.message.reply_text(
                "Не удалось распознать дату/время. Используйте формат:\n"
                "YYYY-MM-DD или YYYY-MM-DD HH:MM"
            )
            return

        username = f"id {target_user_id}"
        rec = get_client_record(studio_name, target_user_id)
        if rec and rec.get("username"):
            username = rec["username"]

        set_session_for_client(studio_name, target_user_id, username, dt_obj)

        await update.message.reply_text(
            f"Сеанс для пользователя {target_user_id} сохранён на {dt_obj.strftime('%Y-%m-%d %H:%M')}."
        )

    async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_admin_chat(update.effective_chat.id, admin_ids):
            return

        leads = get_clients_by_status(studio_name, status="lead")
        clients = get_clients_by_status(studio_name, status="client")
        all_clients = get_clients_by_status(studio_name, status=None)
        total = len(all_clients)
        birthdays = sum(1 for c in all_clients if c.get("birthday"))
        with_sessions = sum(1 for c in all_clients if c.get("session_datetime"))

        txt = (
            f"📊 Статистика студии «{studio_name}»:\n\n"
            f"Всего записей в базе: {total}\n"
            f"Лиды: {len(leads)}\n"
            f"Клиенты: {len(clients)}\n"
            f"Есть указанный день рождения: {birthdays}\n"
            f"Есть запланированные/прошедшие сеансы: {with_sessions}\n"
        )
        await update.message.reply_text(txt)

    # === Регистрация хендлеров ===

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("reviews", get_reviews))
    app.add_handler(CommandHandler("leave_review", leave_review))

    app.add_handler(MessageHandler(~filters.Chat(admin_ids) & filters.PHOTO, handle_photo))
    app.add_handler(
        MessageHandler(
            ~filters.Chat(admin_ids) & filters.TEXT & ~filters.COMMAND,
            handle_text,
        )
    )

    if admin_ids:
        app.add_handler(CommandHandler("admin", admin_menu, filters.Chat(admin_ids)))
        app.add_handler(CallbackQueryHandler(admin_menu_callback, pattern="^admin_"))
        app.add_handler(CommandHandler("promo_leads", promo_leads, filters.Chat(admin_ids)))
        app.add_handler(CommandHandler("promo_birthday", promo_birthday, filters.Chat(admin_ids)))
        app.add_handler(CommandHandler("mark_client", mark_client, filters.Chat(admin_ids)))
        app.add_handler(CommandHandler("gen_image", gen_image, filters.Chat(admin_ids)))
        app.add_handler(CommandHandler("broadcast", broadcast, filters.Chat(admin_ids)))
        app.add_handler(CommandHandler("set_session", set_session, filters.Chat(admin_ids)))
        app.add_handler(CommandHandler("stats", stats, filters.Chat(admin_ids)))

        app.add_handler(
            MessageHandler(
                filters.Chat(admin_ids) & filters.REPLY & ~filters.COMMAND,
                admin_reply,
            )
        )
        app.add_handler(
            MessageHandler(
                filters.Chat(admin_ids) & filters.TEXT & ~filters.COMMAND & ~filters.REPLY,
                admin_assistant,
            )
        )
        app.add_handler(
            MessageHandler(
                filters.Chat(admin_ids) & filters.PHOTO,
                admin_photo,
            )
        )

    logging.info(f"✅ Бот {studio_name} запущен")
    print(f"🔗 Бот активен: {studio_name} (token: {token[:15]}...)")

    app.run_polling()


# === Главный запуск ===
def main():
    configs = load_bot_configs()

    if not configs:
        print("❌ Нет конфигураций в bots_config/")
        return

    threads = []

    for cfg in configs:
        t = threading.Thread(target=run_single_bot, args=(cfg,), daemon=True)
        t.start()
        threads.append(t)

    for t in threads:
        t.join()


if __name__ == "__main__":
    main()


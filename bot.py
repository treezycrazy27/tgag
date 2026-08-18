import os
import io
import logging
import asyncio
from typing import Dict, List

from telegram import Update, InputMediaPhoto
from telegram.ext import (
    ApplicationBuilder,
    ContextTypes,
    MessageHandler,
    CommandHandler,
    filters,
)

import google.generativeai as genai

# ---------------------------------------------------------------------------
# НАСТРОЙКИ (берутся из переменных окружения — задаются в Railway)
# ---------------------------------------------------------------------------
BOT_TOKEN = os.environ["BOT_TOKEN"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
CHANNEL_ID = os.environ["CHANNEL_ID"]  # например: @my_vent_channel или -1001234567890
ADMIN_IDS = [int(x) for x in os.environ.get("ADMIN_IDS", "").split(",") if x.strip()]
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.0-flash")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("ventbot")

genai.configure(api_key=GEMINI_API_KEY)
model = genai.GenerativeModel(GEMINI_MODEL)

# Буфер для альбомов фото (media_group), чтобы дождаться всех фото из одной отправки
pending_groups: Dict[str, dict] = {}

WORK_POST_PROMPT = """Ты — контент-мейкер для Telegram-канала компании, которая занимается
продажей и монтажом систем вентиляции. Тебе присылают фото с объекта и краткое
описание от мастера. Твоя задача — написать живой, продающий, но не приторный пост
для подписчиков канала.

Требования к посту:
- Стиль: простой, дружелюбный, экспертный, без канцелярита.
- Структура: короткий цепляющий заголовок (1 строка) + 3-6 предложений о том, что
  сделано, какие сложности решили, какой результат получил клиент.
- В конце — мягкий призыв к действию (написать в бота/канал за расчётом стоимости).
- Используй 3-6 уместных эмодзи, без перебора.
- Не выдумывай факты, которых нет в описании мастера — если данных мало, пиши общими,
  но естественными фразами.
- Не используй хэштеги больше 3 штук, в конце поста.

Описание от мастера:
{description}

Напиши только текст поста, без пояснений от себя."""

GENERIC_POST_PROMPT = """Ты — контент-мейкер Telegram-канала компании по продаже и монтажу
систем вентиляции. Сегодня нет свежего объекта для поста, поэтому напиши полезный или
интересный пост на тему вентиляции, микроклимата, качества воздуха, экономии на
отоплении/охлаждении, частых ошибок при монтаже и т.п. (выбери одну конкретную тему сам,
каждый раз новую и разнообразную).

Требования:
- Заголовок (1 строка) + 3-6 предложений полезного контента.
- Стиль живой, экспертный, без канцелярита.
- В конце — мягкий призыв написать в бота/канал за консультацией.
- 3-6 уместных эмодзи, до 3 хэштегов в конце.

Напиши только текст поста, без пояснений от себя."""


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


async def generate_work_post(description: str, image_bytes_list: List[bytes]) -> str:
    parts = [WORK_POST_PROMPT.format(description=description or "Мастер не оставил описание.")]
    for img in image_bytes_list:
        parts.append({"mime_type": "image/jpeg", "data": img})
    resp = await asyncio.to_thread(model.generate_content, parts)
    return resp.text.strip()


async def generate_generic_post() -> str:
    resp = await asyncio.to_thread(model.generate_content, GENERIC_POST_PROMPT)
    return resp.text.strip()


# ---------------------------------------------------------------------------
# ОБРАБОТКА ФОТО ОТ АДМИНА (одиночное фото или альбом)
# ---------------------------------------------------------------------------
async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text("Этот бот принимает материалы только от администратора.")
        return

    message = update.message
    file_id = message.photo[-1].file_id
    caption = message.caption or ""
    group_id = message.media_group_id

    if group_id:
        # Часть альбома — копим фото и ждём, пока придут остальные
        entry = pending_groups.setdefault(group_id, {"file_ids": [], "caption": "", "chat_id": message.chat_id})
        entry["file_ids"].append(file_id)
        if caption:
            entry["caption"] = caption

        # Перезапускаем таймер обработки на 2 секунды
        job_name = f"group_{group_id}"
        for job in context.job_queue.get_jobs_by_name(job_name):
            job.schedule_removal()
        context.job_queue.run_once(
            process_group, when=2.0, name=job_name, data={"group_id": group_id}
        )
    else:
        await process_and_post(context, [file_id], caption, message.chat_id)


async def process_group(context: ContextTypes.DEFAULT_TYPE):
    group_id = context.job.data["group_id"]
    entry = pending_groups.pop(group_id, None)
    if not entry:
        return
    await process_and_post(context, entry["file_ids"], entry["caption"], entry["chat_id"])


async def process_and_post(context: ContextTypes.DEFAULT_TYPE, file_ids: List[str], caption: str, chat_id: int):
    status_msg = await context.bot.send_message(chat_id, "🤖 Обрабатываю фото и готовлю пост...")

    # Скачиваем фото в память
    image_bytes_list = []
    for fid in file_ids:
        tg_file = await context.bot.get_file(fid)
        buf = io.BytesIO()
        await tg_file.download_to_memory(out=buf)
        image_bytes_list.append(buf.getvalue())

    try:
        post_text = await generate_work_post(caption, image_bytes_list)
    except Exception as e:
        log.exception("Gemini error")
        await status_msg.edit_text(f"❌ Ошибка генерации текста: {e}")
        return

    # Публикуем в канал
    try:
        if len(file_ids) == 1:
            await context.bot.send_photo(CHANNEL_ID, file_ids[0], caption=post_text)
        else:
            media = [InputMediaPhoto(fid) for fid in file_ids]
            media[0] = InputMediaPhoto(file_ids[0], caption=post_text)
            await context.bot.send_media_group(CHANNEL_ID, media)
    except Exception as e:
        log.exception("Ошибка публикации в канал")
        await status_msg.edit_text(
            f"❌ Не смог опубликовать в канал ({e}).\n\nВот сгенерированный текст:\n\n{post_text}"
        )
        return

    await status_msg.edit_text("✅ Пост опубликован в канал!\n\n" + post_text)


# ---------------------------------------------------------------------------
# КОМАНДЫ
# ---------------------------------------------------------------------------
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_admin(update.effective_user.id):
        await update.message.reply_text(
            "Привет! Пришли мне фото (одно или альбом) с подписью-описанием "
            "выполненных работ — я сделаю из этого пост и опубликую в канал.\n\n"
            "Команда /post — сгенерировать и опубликовать пост на общую тему вентиляции "
            "(если нет свежего объекта)."
        )
    else:
        await update.message.reply_text("Привет! Этот бот ведёт канал о вентиляции 🙂")


async def cmd_generic_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    status_msg = await update.message.reply_text("🤖 Генерирую пост на общую тему...")
    try:
        text = await generate_generic_post()
        await context.bot.send_message(CHANNEL_ID, text)
        await status_msg.edit_text("✅ Опубликовано в канал:\n\n" + text)
    except Exception as e:
        log.exception("Ошибка generic-поста")
        await status_msg.edit_text(f"❌ Ошибка: {e}")


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Если админ просто пишет текст без фото — можно тоже сделать из этого пост
    if not is_admin(update.effective_user.id):
        return
    text = update.message.text
    status_msg = await update.message.reply_text("🤖 Готовлю пост из текста...")
    try:
        post_text = await generate_work_post(text, [])
        await context.bot.send_message(CHANNEL_ID, post_text)
        await status_msg.edit_text("✅ Опубликовано в канал:\n\n" + post_text)
    except Exception as e:
        log.exception("Ошибка text-поста")
        await status_msg.edit_text(f"❌ Ошибка: {e}")


def main():
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("post", cmd_generic_post))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    log.info("Бот запущен")
    app.run_polling()


if __name__ == "__main__":
    main()

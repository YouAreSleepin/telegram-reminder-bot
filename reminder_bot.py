"""
Напоминалка-бот для Telegram на python-telegram-bot (v21+).

Возможности:
  /add <время> <текст>   — добавить напоминание ("через 10 минут", "в 15:30", ...)
  /reminders             — список активных напоминаний
  /del <id>              — удалить напоминание
  /clear                 — удалить все напоминания
  /help                  — справка

Обычное текстовое сообщение тоже понимается как напоминание:
  "в 18:30 позвонить маме"  /  "через 2 часа полив цветов"  /  "завтра в 9 утра созвон"

Напоминания хранятся в JSON-файле и переживают перезапуск бота:
при старте просроченные напоминания отправляются сразу, будущие — по таймеру.
"""

import html
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ---------------------------------------------------------------------------
# Настройки
# ---------------------------------------------------------------------------

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN", "")

MY_CHAT_ID = int(os.getenv("MY_CHAT_ID", "0")) or None  # ваш chat_id (см. /start)
DATA_FILE = Path(os.getenv("DATA_FILE", "reminders.json"))
TIMEZONE_OFFSET_HOURS = float(os.getenv("TZ_OFFSET_HOURS", "3"))  # МСК = 3

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("reminder_bot")

# ---------------------------------------------------------------------------
# Хранилище напоминаний (JSON)
# ---------------------------------------------------------------------------


USER_TZ = timezone(timedelta(hours=TIMEZONE_OFFSET_HOURS))


def local_now() -> datetime:
    """Текущее время пользователя как aware-datetime в USER_TZ."""
    return datetime.now(USER_TZ)


def load_reminders() -> dict:
    if DATA_FILE.exists():
        try:
            return json.loads(DATA_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            logger.exception("Не удалось прочитать %s, начинаем с чистого файла", DATA_FILE)
    return {"next_id": 1, "items": []}


def save_reminders(store: dict) -> None:
    tmp = DATA_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(DATA_FILE)


# ---------------------------------------------------------------------------
# Парсинг времени из текста
# ---------------------------------------------------------------------------

REL_RE = re.compile(
    r"через\s*(\d+)\s*"
    r"(секунд\w*|сек\b|минут\w*|мин\b|час\w*|ч\b|дней|день|дня|дн\w*|сутки|суток|сут\w*)",
    re.IGNORECASE,
)
ABS_RE = re.compile(r"\b(?:в\s*)?([01]?\d|2[0-3])[:.](\d{2})\b")

# Единицы, распознаваемые после «через N ...»
DAY_WORDS = {"день", "дня", "дней", "дн", "суток", "сутки", "сут"}


def _unit_of(word: str) -> str | None:
    """Определяет timedelta-единицу по русскому слову (в нижнем регистре)."""
    if word.startswith(("секунд", "сек")):
        return "seconds"
    if word.startswith(("минут", "мин")):
        return "minutes"
    if word == "ч" or word.startswith("час"):
        return "hours"
    if word in DAY_WORDS or word.startswith(("дн", "сут")):
        return "days"
    return None


def parse_when(text: str) -> tuple[datetime | None, str]:
    """Пытается вытащить время из текста. Возвращает (время_напоминания, текст_без_времени)."""
    now = local_now()

    # 1) "через N минут/часов/...".
    m = REL_RE.search(text)
    if m:
        amount = int(m.group(1))
        unit = _unit_of(m.group(2).lower())
        if unit:
            when = now + timedelta(**{unit: amount})
            rest = (text[: m.start()] + text[m.end():]).strip(" ,.;-")
            return when, rest

    # 2) "завтра в HH:MM" / "послезавтра в HH:MM"
    day_shift = 0
    tomorrow = False
    if re.search(r"\bпослезавтра\b", text, re.IGNORECASE):
        day_shift, tomorrow = 2, True
    elif re.search(r"\bзавтра\b", text, re.IGNORECASE):
        day_shift, tomorrow = 1, True

    m = ABS_RE.search(text)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
        when = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if tomorrow:
            when += timedelta(days=day_shift)
        elif when <= now:
            when += timedelta(days=1)  # время уже прошло сегодня -> завтра
        rest = (text[: m.start()] + text[m.end():]).strip(" ,.;-")
        rest = re.sub(r"^(завтра|послезавтра)\s*", "", rest, flags=re.IGNORECASE).strip()
        return when, rest

    # 3) "через N (что угодно)" — например «через полтора часа», «через неделю»
    m = re.search(r"\bчерез\s+([^\s,.;]+)", text, re.IGNORECASE)
    if m:
        word = m.group(1).lower()
        approx_days = {
            "неделю": 7, "неделя": 7, "недели": 7, "недель": 7,
            "месяц": 30, "месяца": 30, "месяцев": 30,
            "полгода": 182, "год": 365, "года": 365, "лет": 365,
        }.get(word)
        if approx_days:
            when = now + timedelta(days=approx_days)
            rest = (text[: m.start()] + text[m.end():]).strip(" ,.;-")
            return when, rest

    return None, text


def humanize(dt: datetime) -> str:
    return dt.strftime("%d.%m.%Y %H:%M")


# ---------------------------------------------------------------------------
# Планировщик (PTB JobQueue)
# ---------------------------------------------------------------------------


async def send_reminder_callback(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Вызывается JobQueue в момент срабатывания напоминания."""
    reminder_id = context.job.data
    store = load_reminders()
    item = next((i for i in store["items"] if i["id"] == reminder_id), None)
    if item is None:  # удалено пользователем
        return

    store["items"] = [i for i in store["items"] if i["id"] != reminder_id]
    save_reminders(store)

    chat_id = MY_CHAT_ID or item.get("chat_id")
    if not chat_id:
        return
    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"⏰ <b>Напоминание:</b>\n\n{html.escape(item['text'])}",
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        logger.exception("Не удалось отправить напоминание #%s", reminder_id)


def schedule_reminder(context: ContextTypes.DEFAULT_TYPE, item: dict) -> None:
    """Ставит напоминание в JobQueue на нужный момент (в поясе пользователя)."""
    when = datetime.fromisoformat(item["when"])
    if when.tzinfo is None:
        when = when.replace(tzinfo=USER_TZ)
    context.job_queue.run_once(
        send_reminder_callback,
        when=when,
        data=item["id"],
        name=f"reminder-{item['id']}",
    )


# ---------------------------------------------------------------------------
# Обработчики команд
# ---------------------------------------------------------------------------


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    await update.message.reply_text(
        "👋 Привет! Я напоминалка.\n\n"
        "Просто напиши мне, что и когда напомнить:\n"
        "  • «через 10 минут проверить духовку»\n"
        "  • «в 15:30 созвон с клиентом»\n"
        "  • «завтра в 9:00 заняться спортом»\n\n"
        "Или используй команду /add.\n\n"
        f"Твой chat_id: <code>{chat_id}</code>\n"
        "(Запиши его в .env как MY_CHAT_ID, чтобы бот слал напоминания именно тебе.)",
        parse_mode=ParseMode.HTML,
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "ℹ️ Команды:\n"
        "/add <время> <текст> — добавить напоминание\n"
        "/reminders — список напоминаний\n"
        "/del <id> — удалить напоминание\n"
        "/clear — удалить все\n\n"
        "Форматы времени: «через 30 минут», «в 18:45», «завтра в 8:00», «через 2 дня».\n"
        "Можно и просто текстом: «в 7:30 утренняя пробежка»."
    )


async def add_reminder(
    update: Update, context: ContextTypes.DEFAULT_TYPE, raw_text: str
) -> bool:
    """Добавляет напоминание. Возвращает True, если успех."""
    when, text = parse_when(raw_text)
    if when is None:
        return False
    if not text:
        text = "напоминание"

    store = load_reminders()
    item = {
        "id": store["next_id"],
        "text": text,
        "when": when.isoformat(timespec="minutes"),
        "chat_id": update.effective_chat.id,
    }
    store["next_id"] += 1
    store["items"].append(item)
    save_reminders(store)

    if context.job_queue is not None:
        schedule_reminder(context, item)

    delay_min = (when - local_now()).total_seconds() / 60
    await update.effective_message.reply_text(
        f"✅ Напомню #{item['id']} «{text}»\n⏳ {humanize(when)} (через ~{round(delay_min)} мин)"
    )
    return True


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    raw = " ".join(context.args) if context.args else ""
    if not raw or not await add_reminder(update, context, raw):
        await update.message.reply_text(
            "Не понял время 😕 Примеры:\n"
            "/add через 10 минут полить цветы\n"
            "/add в 18:30 забрать детей из школы\n"
            "/add завтра в 9:00 стендап"
        )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ok = await add_reminder(update, context, update.message.text)
    if not ok:
        await update.message.reply_text(
            "Не нашёл время в сообщении 🤔 Напиши, например:\n"
            "«через 15 минут чай» или «в 20:00 фильм»."
        )


async def cmd_reminders(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    store = load_reminders()
    items = sorted(store["items"], key=lambda i: i["when"])
    if not items:
        await update.message.reply_text("📭 Активных напоминаний нет.")
        return
    lines = ["📋 <b>Ваши напоминания:</b>"]
    for i in items:
        lines.append(f"#{i['id']}  ⏳ {humanize(datetime.fromisoformat(i['when']))} — {html.escape(i['text'])}")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def cmd_del(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Использование: /del <id>")
        return
    try:
        rid = int(context.args[0])
    except ValueError:
        await update.message.reply_text("id должен быть числом.")
        return

    store = load_reminders()
    before = len(store["items"])
    store["items"] = [i for i in store["items"] if i["id"] != rid]
    if len(store["items"]) == before:
        await update.message.reply_text(f"Напоминание #{rid} не найдено.")
        return
    save_reminders(store)

    if context.job_queue is not None:
        for job in context.job_queue.get_jobs_by_name(f"reminder-{rid}"):
            job.schedule_removal()
    await update.message.reply_text(f"🗑 Напоминание #{rid} удалено.")


async def cmd_clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    store = load_reminders()
    count = len(store["items"])
    store["items"] = []
    save_reminders(store)
    if context.job_queue is not None:
        for job in context.job_queue.jobs():
            if job.name and job.name.startswith("reminder-"):
                job.schedule_removal()
    await update.message.reply_text(f"🧹 Удалено напоминаний: {count}.")


# ---------------------------------------------------------------------------
# Восстановление напоминаний после перезапуска
# ---------------------------------------------------------------------------


async def post_init(application: Application) -> None:
    store = load_reminders()
    now = local_now()
    due, future = [], []
    for item in store["items"]:
        when = datetime.fromisoformat(item["when"])
        if when.tzinfo is None:
            when = when.replace(tzinfo=USER_TZ)
        (due if when <= now else future).append((item, when))

    # Просроченные — отправляем сразу
    for item, when in due:
        chat_id = MY_CHAT_ID or item.get("chat_id")
        if chat_id:
            try:
                await application.bot.send_message(
                    chat_id=chat_id,
                    text=(
                        f"⏰ <b>Напоминание (по времени: {humanize(when)}):</b>\n\n"
                        f"{html.escape(item['text'])}"
                    ),
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                logger.exception("post_init: не удалось отправить #%s", item["id"])
        store["items"].remove(item)

    # Будущие — ставим в очередь
    for item, _ in future:
        when = datetime.fromisoformat(item["when"])
        if when.tzinfo is None:
            when = when.replace(tzinfo=USER_TZ)
        application.job_queue.run_once(
            send_reminder_callback,
            when=when,
            data=item["id"],
            name=f"reminder-{item['id']}",
        )

    save_reminders(store)
    logger.info("post_init: восстановлено %d отложенных, %d срочных", len(future), len(due))


# ---------------------------------------------------------------------------
# Запуск
# ---------------------------------------------------------------------------


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.exception("Необработанная ошибка при обработке апдейта", exc_info=context.error)


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("Укажите BOT_TOKEN в файле .env (получить у @BotFather).")

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    if application.job_queue is None:
        logger.warning(
            "JobQueue недоступна. Установите APScheduler: pip install 'python-telegram-bot[job-queue]'. "
            "Без неё напоминания не будут срабатывать."
        )

    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("help", cmd_help))
    application.add_handler(CommandHandler("add", cmd_add))
    application.add_handler(CommandHandler("reminders", cmd_reminders))
    application.add_handler(CommandHandler(["del", "delete", "удалить"], cmd_del))
    application.add_handler(CommandHandler("clear", cmd_clear))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    application.add_error_handler(error_handler)

    logger.info("Бот запущен. Ожидание сообщений...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()

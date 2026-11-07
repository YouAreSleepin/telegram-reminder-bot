"""
Простой Telegram-бот на Python (aiogram 3.x).

Запуск:
    1. Получите токен у @BotFather в Telegram.
    2. Укажите токен в файле .env (BOT_TOKEN=... ) или в переменной окружения.
    3. Установите зависимости: pip install -r requirements.txt
    4. Запустите бота: python bot.py
"""

import asyncio
import logging
import os

from dotenv import load_dotenv

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

# Загрузка переменных окружения из файла .env (если он существует)
load_dotenv()

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("telegram-bot")

# Роутер с обработчиками
router = Router()


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    """Обработчик команды /start."""
    await message.answer(
        f"Привет, {message.from_user.first_name}! 👋\n\n"
        "Я пример Telegram-бота. Доступные команды:\n"
        "/help — справка\n"
        "/echo <текст> — повторить ваш текст\n"
        "/ping — проверить, что бот жив"
    )


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    """Обработчик команды /help."""
    await message.answer(
        "Справка:\n"
        "• /start — знакомство\n"
        "• /echo <текст> — бот вернёт тот же текст\n"
        "• /ping — бот ответит «pong»\n"
        "• Отправьте любое сообщение — бот ответит на него."
    )


@router.message(Command("ping"))
async def cmd_ping(message: Message) -> None:
    """Обработчик команды /ping."""
    await message.reply("pong 🏓")


@router.message(Command("echo"))
async def cmd_echo(message: Message) -> None:
    """Обработчик команды /echo: возвращает текст после команды."""
    text = message.text.split(maxsplit=1)
    if len(text) < 2 or not text[1].strip():
        await message.answer("Использование: /echo <текст>")
        return
    await message.answer(text[1])


@router.message(F.text)
async def handle_text(message: Message) -> None:
    """Ответ на любое текстовое сообщение, не являющееся командой."""
    await message.answer(f"Вы написали: «{message.text}»")


@router.message(F.photo)
async def handle_photo(message: Message) -> None:
    """Ответ на фото."""
    await message.answer("Красивое фото! 📷 (но я его не сохраню)")


@router.message()
async def handle_other(message: Message) -> None:
    """Fallback для остальных типов сообщений."""
    await message.answer("Я умею отвечать только на текстовые сообщения и фото.")


async def main() -> None:
    """Точка входа: создаёт бота, регистрирует роутер и запускает long polling."""
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise RuntimeError(
            "Не найден токен бота. Передайте его через переменную окружения BOT_TOKEN "
            "(например, в файле .env)."
        )

    bot = Bot(token=token)
    dp = Dispatcher()
    dp.include_router(router)

    logger.info("Бот запущен, начинаю polling...")
    # delete_webhook + drop_pending_updates — чтобы не обрабатывать старые сообщения
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Бот остановлен.")

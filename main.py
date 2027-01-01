import asyncio
import logging
import os
import sys

import aiohttp
from aiogram import Bot, Dispatcher, types
from aiogram.filters import CommandStart

from glyph_ai import GlyphAI

logging.basicConfig(level=logging.INFO, stream=sys.stdout, force=True)
log = logging.getLogger("main")

# Всё это задаётся в переменных окружения на хостинге, не в коде
BOT_TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TOKEN")
AI_API_KEY = os.getenv("AI_API_KEY")
AI_MODEL = os.getenv("AI_MODEL")
AI_URL = os.getenv("AI_URL") or "https://openrouter.ai/api/v1/chat/completions"


async def ask_ai(message: types.Message) -> tuple[str, int]:
    if not AI_API_KEY or not AI_MODEL:
        return "Не заданы AI_API_KEY и AI_MODEL в настройках хостинга.", 0

    headers = {"Authorization": f"Bearer {AI_API_KEY}"}
    body = {
        "model": AI_MODEL,
        "messages": [{"role": "user", "content": message.text}],
    }
    timeout = aiohttp.ClientTimeout(total=80)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(AI_URL, json=body, headers=headers) as response:
            if response.status != 200:
                error = await response.text()
                log.error("Ошибка ИИ %s: %s", response.status, error[:500])
                return f"Сервис ИИ вернул ошибку {response.status}.", 0
            data = await response.json()

    reply = data["choices"][0]["message"].get("content") or ""
    tokens = (data.get("usage") or {}).get("total_tokens", 0)
    return reply, tokens


async def start(message: types.Message) -> None:
    await message.answer("Привет! Напиши мне вопрос.", parse_mode=None)


async def main() -> None:
    if not BOT_TOKEN:
        log.error("Нет BOT_TOKEN в переменных окружения")
        return

    bot = Bot(BOT_TOKEN)
    dp = Dispatcher()
    dp.message.register(start, CommandStart())
    dp.include_router(GlyphAI(ask_ai=ask_ai).router)

    await bot.delete_webhook()
    log.info("Бот запущен")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())

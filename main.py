# glyph_ai.py — полный рабочий хендлер ИИ для Glyph (aiogram 3.15, Python 3.10+)
import asyncio
import json
import logging
import re
from typing import Any, Callable, Awaitable

from aiogram import Router, F, types
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError

log = logging.getLogger(__name__)
router = Router()

TG_LIMIT = 4000
ANSWER_TIMEOUT = 180
TYPING_EVERY = 5


# ---------------- утилиты ----------------

def split_text(text: str, limit: int = TG_LIMIT) -> list[str]:
    text = (text or "").strip() or "…"
    if len(text) <= limit:
        return [text]
    parts, buf = [], ""
    for line in text.splitlines(keepends=True):
        if len(buf) + len(line) > limit:
            if buf:
                parts.append(buf)
                buf = ""
            while len(line) > limit:
                parts.append(line[:limit])
                line = line[limit:]
        buf += line
    if buf:
        parts.append(buf)
    return parts


def parse_master(raw: str) -> tuple[str, str | None]:
    if not raw:
        return "", None
    candidates = [raw] + re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.S)
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except Exception:
            continue
        if isinstance(data, dict):
            text = data.get("text") or data.get("answer") or ""
            prompt = data.get("image_prompt") or data.get("image") or None
            if text or prompt:
                return str(text), (str(prompt) if prompt else None)
    return raw, None


async def safe_answer(message: types.Message, text: str) -> None:
    for chunk in split_text(text):
        await message.answer(chunk, parse_mode=None, disable_web_page_preview=True)


async def typing_loop(chat_id: int, bot) -> None:
    try:
        while True:
            try:
                await bot.send_chat_action(chat_id, ChatAction.TYPING)
            except Exception:
                pass
            await asyncio.sleep(TYPING_EVERY)
    except asyncio.CancelledError:
        return


# ---------------- мосты к твоему коду ----------------
# Передаются при инициализации, чтобы не ломать остальной main.py.

AskAI = Callable[[types.Message], Awaitable[tuple[str, int]]]
MakeImage = Callable[[str], Awaitable[Any]]
Charge = Callable[[int, int], Awaitable[None]]


class GlyphAI:
    def __init__(self, ask_ai: AskAI, make_image: MakeImage | None = None,
                 charge: Charge | None = None, is_master: Callable[[int], bool] | None = None):
        self.ask_ai = ask_ai
        self.make_image = make_image
        self.charge = charge
        self.is_master = is_master or (lambda uid: False)
        self.router = Router()
        self.router.message.register(self.handle_text, F.text & ~F.text.startswith("/"))

    async def handle_text(self, message: types.Message, bot) -> None:
        if not message.text:
            return

        status: types.Message | None = None
        try:
            status = await message.answer("Думаю…", parse_mode=None)
        except (TelegramBadRequest, TelegramNetworkError):
            log.warning("placeholder не отправился", exc_info=True)

        typing_task = asyncio.create_task(typing_loop(message.chat.id, bot))

        reply, image_prompt, tokens = "", None, 0

        # 1) запрос к модели
        try:
            reply, tokens = await asyncio.wait_for(self.ask_ai(message), timeout=ANSWER_TIMEOUT)
        except asyncio.TimeoutError:
            typing_task.cancel()
            if status:
                try:
                    await status.edit_text("Модель не ответила за 3 минуты, попробуй ещё раз.", parse_mode=None)
                except Exception:
                    pass
            log.warning("timeout user=%s", message.from_user.id)
            return
        except Exception as error:
            typing_task.cancel()
            log.exception("AI request failed user=%s", message.from_user.id)
            if status:
                try:
                    await status.edit_text(f"Модель не ответила: {type(error).__name__}", parse_mode=None)
                except Exception:
                    pass
            return

        # 2) Master-режим может вернуть JSON
        if isinstance(reply, str) and reply.lstrip().startswith("{") and self.is_master(message.from_user.id):
            reply, image_prompt = parse_master(reply)

        if not reply and not image_prompt:
            typing_task.cancel()
            if status:
                try:
                    await status.edit_text("Пустой ответ, переформулируй вопрос.", parse_mode=None)
                except Exception:
                    pass
            return

        # 3) сначала текст — главное
        if reply:
            try:
                await safe_answer(message, reply)
            except Exception as error:
                typing_task.cancel()
                log.exception("send failed user=%s", message.from_user.id)
                try:
                    await message.answer(
                        f"Не смог отправить ответ: {type(error).__name__}: {error}"[:900],
                        parse_mode=None,
                    )
                except Exception:
                    log.exception("cannot report error")
                return

        # 4) потом картинку
        if image_prompt and self.make_image:
            try:
                photo = await self.make_image(image_prompt)
                await message.answer_photo(photo)
            except Exception:
                log.exception("image failed")
                try:
                    await message.answer("Картинку нарисовать не смог.", parse_mode=None)
                except Exception:
                    pass

        # 5) placeholder убираем только после успеха
        typing_task.cancel()
        if status:
            try:
                await status.delete()
            except Exception:
                log.warning("placeholder delete failed", exc_info=True)

        # 6) списание отдельно — его ошибка не ломает отправку
        if tokens and self.charge:
            try:
                await self.charge(message.from_user.id, tokens)
            except Exception:
                log.exception("charge failed user=%s", message.from_user.id)


# ---------------- подключение в main.py ----------------

def setup_ai(dp, ask_ai: AskAI, make_image=None, charge=None, is_master=None) -> GlyphAI:
    """
    В main.py после создания dp:

        from glyph_ai import setup_ai
        setup_ai(dp, ask_ai=my_ask_ai, make_image=my_image, charge=my_charge, is_master=my_is_master)

    Подключать ПОСЛЕ остальных роутеров, чтобы команды не перехватывались.
    """
    ai = GlyphAI(ask_ai=ask_ai, make_image=make_image, charge=charge, is_master=is_master)
    dp.include_router(ai.router)
    return ai

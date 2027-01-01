# glyph_ai.py — ответ без "Думаю…", только нативный typing (aiogram 3.15, Python 3.10+)
import asyncio
import json
import logging
import re
from typing import Any, Callable, Awaitable

from aiogram import Router, F, types
from aiogram.enums import ChatAction

log = logging.getLogger(__name__)
router = Router()

TG_LIMIT = 4000
ANSWER_TIMEOUT = 180
TYPING_EVERY = 4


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


async def typing_loop(chat_id: int, bot) -> None:
    """Только нативный статус в шапке чата. В переписке ничего не появляется."""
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

        # никакого сообщения-заглушки: только typing в шапке
        typing_task = asyncio.create_task(typing_loop(message.chat.id, bot))

        reply, image_prompt, tokens = "", None, 0

        # 1) запрос к модели
        try:
            reply, tokens = await asyncio.wait_for(self.ask_ai(message), timeout=ANSWER_TIMEOUT)
        except asyncio.TimeoutError:
            typing_task.cancel()
            log.warning("timeout user=%s", message.from_user.id)
            await self._say(message, "Модель не ответила за 3 минуты, попробуй ещё раз.")
            return
        except Exception as error:
            typing_task.cancel()
            log.exception("AI request failed user=%s", message.from_user.id)
            await self._say(message, f"Модель не ответила: {type(error).__name__}")
            return

        # 2) Master-режим может вернуть JSON
        if isinstance(reply, str) and reply.lstrip().startswith("{") and self.is_master(message.from_user.id):
            reply, image_prompt = parse_master(reply)

        if not reply and not image_prompt:
            typing_task.cancel()
            await self._say(message, "Пустой ответ, переформулируй вопрос.")
            return

        # 3) картинка первой, чтобы текст шёл последним и его ошибка была видна
        if image_prompt and self.make_image:
            try:
                photo = await self.make_image(image_prompt)
                await message.answer_photo(photo)
            except Exception:
                log.exception("image failed user=%s", message.from_user.id)
                await self._say(message, "Картинку нарисовать не смог.")

        # 4) текст ответа — без parse_mode, нарезка по 4000
        if reply:
            try:
                for chunk in split_text(reply):
                    await message.answer(chunk, parse_mode=None, disable_web_page_preview=True)
            except Exception as error:
                log.exception("send failed user=%s", message.from_user.id)
                await self._say(message, f"Ошибка отправки: {type(error).__name__}: {error}"[:900])
                typing_task.cancel()
                return

        typing_task.cancel()

        # 5) списание отдельно — не ломает отправку
        if tokens and self.charge:
            try:
                await self.charge(message.from_user.id, tokens)
            except Exception:
                log.exception("charge failed user=%s", message.from_user.id)

    @staticmethod
    async def _say(message: types.Message, text: str) -> None:
        try:
            await message.answer(text, parse_mode=None)
        except Exception:
            log.exception("cannot reply")


# ---------------- подключение в main.py ----------------

def setup_ai(dp, ask_ai: AskAI, make_image=None, charge=None, is_master=None) -> GlyphAI:
    """
    После создания dp, ПОСЛЕ остальных роутеров:

        from glyph_ai import setup_ai
        setup_ai(dp, ask_ai=my_ask_ai, make_image=my_make_image,
                 charge=my_charge, is_master=lambda uid: get_mode(uid) == "master")
    """
    ai = GlyphAI(ask_ai=ask_ai, make_image=make_image, charge=charge, is_master=is_master)
    dp.include_router(ai.router)
    return ai

# glyph_ai.py — как было, без заглушки "Думаю…", ответ сразу (aiogram 3.15)
import json
import logging
import re
from typing import Any, Callable, Awaitable

from aiogram import Router, F, types

log = logging.getLogger(__name__)
router = Router()

TG_LIMIT = 4000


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

    async def handle_text(self, message: types.Message) -> None:
        if not message.text:
            return

        reply, image_prompt, tokens = "", None, 0

        try:
            result = await self.ask_ai(message)
        except Exception as error:
            log.exception("AI request failed")
            await self._say(message, f"Модель не ответила: {type(error).__name__}")
            return

        if isinstance(result, tuple):
            reply = result[0] or ""
            tokens = result[1] if len(result) > 1 and isinstance(result[1], int) else 0
        else:
            reply = result or ""
        if not isinstance(reply, str):
            reply = str(reply)

        if reply.lstrip().startswith("{") and self.is_master(message.from_user.id):
            reply, image_prompt = parse_master(reply)

        if image_prompt and self.make_image:
            try:
                photo = await self.make_image(image_prompt)
                await message.answer_photo(photo)
            except Exception:
                log.exception("image failed")
                await self._say(message, "Картинку нарисовать не смог.")

        if reply:
            for chunk in split_text(reply):
                await message.answer(chunk, parse_mode=None, disable_web_page_preview=True)

        if tokens and self.charge:
            try:
                await self.charge(message.from_user.id, tokens)
            except Exception:
                log.exception("charge failed")

    @staticmethod
    async def _say(message: types.Message, text: str) -> None:
        try:
            await message.answer(text[:4000], parse_mode=None)
        except Exception:
            log.exception("cannot reply")


def setup_ai(dp, ask_ai: AskAI, make_image=None, charge=None, is_master=None) -> GlyphAI:
    ai = GlyphAI(ask_ai=ask_ai, make_image=make_image, charge=charge, is_master=is_master)
    dp.include_router(ai.router)
    return ai

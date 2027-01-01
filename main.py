# glyph_ai.py — исходная версия с заглушкой "Думаю…"
import json
import logging
import re
from typing import Any, Callable, Awaitable

from aiogram import Router, F, types

log = logging.getLogger(__name__)
router = Router()


def parse_master(raw: str) -> tuple[str, str | None]:
    if not raw:
        return "", None
    try:
        data = json.loads(raw)
    except Exception:
        return raw, None
    if isinstance(data, dict):
        text = data.get("text") or data.get("answer") or ""
        prompt = data.get("image_prompt") or data.get("image") or None
        return str(text), (str(prompt) if prompt else None)
    return raw, None


class GlyphAI:
    def __init__(self, ask_ai, make_image=None, charge=None, is_master=None):
        self.ask_ai = ask_ai
        self.make_image = make_image
        self.charge = charge
        self.is_master = is_master or (lambda uid: False)
        self.router = Router()
        self.router.message.register(self.handle_text, F.text & ~F.text.startswith("/"))

    async def handle_text(self, message: types.Message) -> None:
        if not message.text:
            return

        status = await message.answer("Думаю…", parse_mode=None)
        reply, image_prompt, tokens = "", None, 0

        try:
            result = await self.ask_ai(message)
        except Exception as error:
            await status.delete()
            await message.answer(f"Модель не ответила: {type(error).__name__}")
            return

        if isinstance(result, tuple):
            reply = result[0] or ""
            tokens = result[1] if len(result) > 1 else 0
        else:
            reply = result or ""

        if reply.lstrip().startswith("{") and self.is_master(message.from_user.id):
            reply, image_prompt = parse_master(reply)

        if image_prompt and self.make_image:
            try:
                photo = await self.make_image(image_prompt)
                await message.answer_photo(photo)
            except Exception:
                pass

        await status.delete()

        if reply:
            await message.answer(reply)  # <-- вот здесь текст упирался в parse_mode/лимит 4096

        if tokens and self.charge:
            try:
                await self.charge(message.from_user.id, tokens)
            except Exception:
                pass

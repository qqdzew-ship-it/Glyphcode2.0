# glyph_ai.py — версия с диагностикой. Покажет в чат каждую ошибку этапа.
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
    try:
        while True:
            try:
                await bot.send_chat_action(chat_id, ChatAction.TYPING)
            except Exception:
                pass
            await asyncio.sleep(TYPING_EVERY)
    except asyncio.CancelledError:
        return


# ---------------- мосты ----------------

AskAI = Callable[[types.Message], Awaitable[tuple[str, int]]]
MakeImage = Callable[[str], Awaitable[Any]]
Charge = Callable[[int, int], Awaitable[None]]


class GlyphAI:
    def __init__(self, ask_ai: AskAI, make_image: MakeImage | None = None,
                 charge: Charge | None = None, is_master: Callable[[int], bool] | None = None,
                 debug: bool = True):
        self.ask_ai = ask_ai
        self.make_image = make_image
        self.charge = charge
        self.is_master = is_master or (lambda uid: False)
        self.debug = debug
        self.router = Router()
        # ВАЖНО: без F.text — ловим любой текст, кроме команд, и логируем сам факт входа
        self.router.message.register(self.handle_text)

    async def handle_text(self, message: types.Message, bot) -> None:
        # --- диагностика входа ---
        log.info("HANDLER HIT user=%s text=%r", message.from_user.id if message.from_user else None,
                 (message.text or "")[:60])
        if not message.text or message.text.startswith("/"):
            return  # команды не наши

        typing_task = asyncio.create_task(typing_loop(message.chat.id, bot))

        reply, image_prompt, tokens = "", None, 0

        # 1) модель
        try:
            result = await asyncio.wait_for(self.ask_ai(message), timeout=ANSWER_TIMEOUT)
            log.info("ASK_AI OK type=%s", type(result).__name__)
            if isinstance(result, tuple):
                reply = result[0] if len(result) > 0 else ""
                tokens = result[1] if len(result) > 1 and isinstance(result[1], int) else 0
            else:
                reply = result or ""
            if not isinstance(reply, str):
                reply = str(reply)
        except asyncio.TimeoutError:
            typing_task.cancel()
            log.warning("TIMEOUT user=%s", message.from_user.id)
            await self._say(message, "Модель не ответила за 3 минуты, попробуй ещё раз.")
            return
        except NotImplementedError as error:
            typing_task.cancel()
            log.exception("ASK_AI is a stub — не подключён твой код")
            await self._say(message, "ask_ai не подключён: это заглушка NotImplementedError.")
            return
        except Exception as error:
            typing_task.cancel()
            log.exception("ASK_AI FAILED user=%s", message.from_user.id)
            await self._say(message, f"Модель упала: {type(error).__name__}: {error}"[:900])
            return

        log.info("REPLY len=%s head=%r", len(reply), reply[:80])

        # 2) Master JSON
        if reply.lstrip().startswith("{") and self.is_master(message.from_user.id):
            reply, image_prompt = parse_master(reply)
            log.info("MASTER parsed text_len=%s img=%s", len(reply), bool(image_prompt))

        if not reply and not image_prompt:
            typing_task.cancel()
            log.warning("EMPTY REPLY user=%s", message.from_user.id)
            await self._say(message, "Пустой ответ, переформулируй вопрос.")
            return

        # 3) картинка
        if image_prompt and self.make_image:
            try:
                photo = await self.make_image(image_prompt)
                await message.answer_photo(photo)
                log.info("IMAGE SENT")
            except Exception:
                log.exception("IMAGE FAILED")
                await self._say(message, "Картинку нарисовать не смог.")

        # 4) текст
        if reply:
            chunks = split_text(reply)
            log.info("SEND %s chunk(s)", len(chunks))
            for i, chunk in enumerate(chunks, 1):
                try:
                    await message.answer(chunk, parse_mode=None, disable_web_page_preview=True)
                    log.info("SEND chunk %s/%s OK", i, len(chunks))
                except Exception as error:
                    log.exception("SEND chunk %s/%s FAILED", i, len(chunks))
                    await self._say(message, f"Ошибка отправки: {type(error).__name__}: {error}"[:900])
                    typing_task.cancel()
                    return

        typing_task.cancel()

        # 5) списание
        if tokens and self.charge:
            try:
                await self.charge(message.from_user.id, tokens)
                log.info("CHARGED %s", tokens)
            except Exception:
                log.exception("CHARGE FAILED user=%s", message.from_user.id)

    @staticmethod
    async def _say(message: types.Message, text: str) -> None:
        try:
            await message.answer(text[:4000], parse_mode=None)
        except Exception:
            log.exception("CANNOT REPLY AT ALL — скорее всего бот заблокирован или чат недоступен")


# ---------------- подключение ----------------

def setup_ai(dp, ask_ai: AskAI, make_image=None, charge=None, is_master=None) -> GlyphAI:
    ai = GlyphAI(ask_ai=ask_ai, make_image=make_image, charge=charge, is_master=is_master)
    dp.include_router(ai.router)
    return ai

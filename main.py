import asyncio
import json
import logging
from typing import Optional

from aiogram import Router, F, types

log = logging.getLogger(__name__)

AI_TIMEOUT = 90      # секунд на ответ модели
IMAGE_TIMEOUT = 120  # секунд на картинку
# Лимит Telegram - 4096, но эмодзи считаются за 2 символа, поэтому берём с запасом
CHUNK_SIZE = 2000

router = Router()  # оставлен, если main.py импортирует его; обработчик - в GlyphAI.router


def parse_master(raw: str) -> tuple[str, Optional[str]]:
    if not raw:
        return "", None

    cleaned = raw.strip()
    try:
        data = json.loads(cleaned)
    except ValueError:
        return raw, None

    if not isinstance(data, dict):
        return raw, None

    text = data.get("text") or data.get("answer") or ""
    prompt = data.get("image_prompt") or data.get("image") or None

    # JSON без знакомых ключей: показываем как есть, а не теряем ответ
    if not text and not prompt:
        return raw, None

    return str(text), (str(prompt) if prompt else None)


def split_text(text: str, size: int = CHUNK_SIZE) -> list[str]:
    parts = []
    text = text.strip()
    while len(text) > size:
        cut = text.rfind("\n", 0, size)
        if cut < size // 2:
            cut = text.rfind(" ", 0, size)
        if cut < size // 2:
            cut = size
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        parts.append(text)
    return parts


async def safe_delete(message: types.Message) -> None:
    try:
        await message.delete()
    except Exception:
        log.warning("Не удалось удалить служебное сообщение", exc_info=True)


class GlyphAI:
    def __init__(self, ask_ai, make_image=None, charge=None, is_master=None):
        self.ask_ai = ask_ai
        self.make_image = make_image
        self.charge = charge
        self.is_master = is_master or (lambda uid: False)
        self.router = Router()
        self.router.message.register(self.handle_text, F.text & ~F.text.startswith("/"))

    async def handle_text(self, message: types.Message) -> None:
        if not message.text or not message.from_user:
            return

        user_id = message.from_user.id
        log.info("Получено сообщение от %s", user_id)
        status = await message.answer("Думаю…", parse_mode=None)

        try:
            result = await asyncio.wait_for(self.ask_ai(message), AI_TIMEOUT)

            if isinstance(result, tuple):
                reply = result[0] if result else ""
                tokens = result[1] if len(result) > 1 else 0
            else:
                reply, tokens = result, 0

            reply = str(reply or "")
            image_prompt = None
            if reply.lstrip().startswith("{") and self.is_master(user_id):
                reply, image_prompt = parse_master(reply)

            delivered = False

            # Сначала текст, чтобы он не ждал генерацию картинки.
            # parse_mode=None: символы < > _ * из ответа ИИ не ломают отправку
            for part in split_text(reply):
                await message.answer(part, parse_mode=None)
                delivered = True

            if image_prompt and self.make_image:
                try:
                    photo = await asyncio.wait_for(
                        self.make_image(image_prompt), IMAGE_TIMEOUT
                    )
                    if isinstance(photo, bytes):
                        photo = types.BufferedInputFile(photo, filename="image.png")
                    await message.answer_photo(photo, parse_mode=None)
                    delivered = True
                except Exception:
                    log.exception("Ошибка генерации или отправки картинки")
                    await message.answer("Не получилось сделать картинку.", parse_mode=None)

            if not delivered and not image_prompt:
                log.error("Пустой ответ модели: %r", result)
                await message.answer(
                    "Модель вернула пустой ответ. Попробуйте ещё раз.", parse_mode=None
                )

        except asyncio.TimeoutError:
            log.error("Модель не ответила за %s секунд", AI_TIMEOUT)
            await message.answer(
                "Модель отвечает слишком долго. Попробуйте ещё раз.", parse_mode=None
            )
            return
        except Exception as error:
            log.exception("Ошибка обработки сообщения")
            await message.answer(
                f"Ошибка: {type(error).__name__}. Попробуйте ещё раз.", parse_mode=None
            )
            return
        finally:
            # "Думаю…" удаляется только после отправки ответа или ошибки
            await safe_delete(status)

        if delivered and tokens and self.charge:
            try:
                await self.charge(user_id, tokens)
            except Exception:
                log.exception("Не удалось списать токены у %s", user_id)

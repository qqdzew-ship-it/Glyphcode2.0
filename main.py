# main.py — полный Glyph бот. Aiogram 3.15, Python 3.10+. Запуск: python main.py
# Переменные и соединение с Клинчем — внизу, заполни под себя.

import asyncio
import json
import logging
import os
import re
import sqlite3
import time
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Callable, Awaitable

from aiogram import Bot, Dispatcher, F, Router, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import Message

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("glyph")

API_TOKEN = os.getenv("BOT_TOKEN", "ТВОЙ_ТОКЕН_БОТА")
AI_BASE_URL = os.getenv("AI_BASE_URL", "https://klinch.cloud/v1")
AI_API_KEY = os.getenv("AI_API_KEY", "ТВОЙ_КЛИНЧ_КЛЮЧ")

DAO = os.getenv("DAO_ID", "7347711267")  # админ-цифровой id
DAO_NICK = os.getenv("DAO_NICK", "@Linkedzew")

DATABASE = os.getenv("DATA_DIR", "data")

TG_LIMIT = 4000
ANSWER_TIMEOUT = 180


# ---------------- база (SQLite) ----------------

def db() -> sqlite3.Connection:
    os.makedirs(DATABASE, exist_ok=True)
    conn = sqlite3.connect(os.path.join(DATABASE, "glyph.db"), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with db() as c:
        c.execute(
            """CREATE TABLE IF NOT EXISTS users(
                id INTEGER PRIMARY KEY, username TEXT, nick TEXT,
                mode TEXT DEFAULT 'free', unlimited TEXT DEFAULT NULL,
                created REAL
            )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS history(
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
                role TEXT, content TEXT, created REAL
            )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS usage(
                user_id INTEGER, tokens INTEGER, created REAL
            )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS limits(
                user_id INTEGER, mode TEXT, window_start REAL, tokens_used INTEGER
            )"""
        )


# ---------------- лимиты: скользящее 5-часовое окно ----------------

def get_limit(mode: str) -> int:
    return {"free": 30000, "pro": 60000, "master": 130000}.get(mode, 30000)


def ensure_user(user_id: int, username: str | None = None, nick: str | None = None) -> None:
    with db() as c:
        c.execute("INSERT OR IGNORE INTO users(id, username, nick, created) VALUES (?,?,?,?)",
                  (user_id, username or "", nick or "", time.time()))


def user_mode(user_id: int) -> str:
    with db() as c:
        row = c.execute("SELECT mode, unlimited FROM users WHERE id=?", (user_id,)).fetchone()
    if not row:
        return "free"
    if row["unlimited"]:
        return row["unlimited"]
    return row["mode"]


def can_use(user_id: int, mode: str) -> tuple[bool, int]:
    now = time.time()
    limit = get_limit(mode)
    with db() as c:
        row = c.execute(
            "SELECT tokens_used, window_start FROM limits WHERE user_id=? AND mode=?",
            (user_id, mode)).fetchone()
    if not row:
        return True, limit
    window_start, used = row["window_start"], row["tokens_used"]
    if now - window_start >= 5 * 3600:
        return True, limit
    return used < limit, limit - used


def charge_tokens(user_id: int, mode: str, tokens: int) -> tuple[bool, str]:
    now = time.time()
    limit = get_limit(mode)
    with db() as c:
        row = c.execute(
            "SELECT tokens_used, window_start FROM limits WHERE user_id=? AND mode=?",
            (user_id, mode)).fetchone()
        if not row:
            window_start, used = now, 0
        else:
            window_start, used = row["window_start"], row["tokens_used"]
            if now - window_start >= 5 * 3600:
                window_start, used = now, 0
        new_used = used + tokens
        if new_used > limit:
            left = limit - used
            if left <= 0:
                c.execute("DELETE FROM limits WHERE user_id=? AND mode=?", (user_id, mode))
                return False, "Лимит режима исчерпан"
            return False, f"Не хватает лимита: нужно {tokens}, осталось {left}"
        c.execute(
            "INSERT INTO limits(user_id,mode,window_start,tokens_used) VALUES(?,?,?,?) "
            "ON CONFLICT DO NOTHING", (user_id, mode, window_start, used))
        c.execute(
            "UPDATE limits SET tokens_used=? WHERE user_id=? AND mode=?",
            (new_used, user_id, mode))
        c.execute("INSERT INTO usage(user_id,tokens,created) VALUES(?,?,?)",
                  (user_id, tokens, now))
    return True, ""


def history(user_id: int, limit: int = 20) -> list[dict]:
    with db() as c:
        rows = c.execute(
            "SELECT role, content FROM history WHERE user_id=? ORDER BY id DESC LIMIT ?",
            (user_id, limit)).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


def push_history(user_id: int, role: str, content: str) -> None:
    with db() as c:
        c.execute("INSERT INTO history(user_id,role,content,created) VALUES(?,?,?,?)",
                  (user_id, role, content, time.time()))


# ---------------- разметка и нарезка ----------------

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


# ---------------- ИИ: запрос к Клинчу ----------------

async def ask_model(user_id: int, mode: str, messages: str | list, wants_image: bool = False):
    import httpx
    system = {
        "free": "Ты Glyph, дружелюбный ИИ-ассистент.",
        "pro": "Ты Glyph, продвинутый ИИ-ассистент. Отвечай подробно и точно.",
        "master": "Ты Glyph, мастер-ИИ. Если нужно нарисовать картинку, верни JSON: "
                  '{"text": "…", "image_prompt": "…"}. Иначе просто текст.",
    }[mode]
    url = AI_BASE_URL + "/chat/completions"
    body = {
        "model": mode,
        "messages": ([{"role": "system", "content": system}] + messages if isinstance(messages, list)
                     else [{"role": "system", "content": system},
                           {"role": "user", "content": messages}]),
        "max_tokens": 2048,
    }
    headers = {"Authorization": f"Bearer {AI_API_KEY}"}
    async with httpx.AsyncClient(timeout=ANSWER_TIMEOUT) as client:
        r = await client.post(url, json=body, headers=headers)
        r.raise_for_status()
        data = r.json()
    tokens = data.get("usage", {}).get("total_tokens", 0)
    content = data["choices"][0]["message"]["content"]
    if wants_image:
        prompt = data.get("image_prompt")
        return content, tokens, prompt
    return content, tokens


async def ask_ai(message: Message) -> tuple[str, int]:
    uid = message.from_user.id
    mode = user_mode(uid)
    ok, msg = can_use(uid, mode)
    if not ok:
        raise RuntimeError(msg)
    hist = history(uid)
    if hist:
        hist.append({"role": "user", "content": message.text})
        prompt_messages = hist
    else:
        prompt_messages = message.text
    content, tokens = await ask_model(uid, mode, prompt_messages)
    if not can_use(uid, mode)[0]:
        raise RuntimeError("Лимит превышен")
    charge_tokens(uid, mode, tokens)
    push_history(uid, "user", message.text)
    push_history(uid, "assistant", content)
    return content, tokens


# ---------------- бот и хендлеры ----------------

bot = Bot(API_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
router = Router()


@router.message(Command("start"))
async def cmd_start(message: Message):
    uid = message.from_user.id
    ensure_user(uid, message.from_user.username)
    await message.answer(
        f"Привет, {message.from_user.first_name or 'друг'}!\n"
        "Я Glyph. Пиши мне что угодно или используй команды.\n"
        f"Контакты: {DAO_NICK}")


@router.message(Command("help"))
async def cmd_help(message: Message):
    ensure_user(message.from_user.id)
    await message.answer(
        "/help — список команд\n/start — начать\n/modes — режимы\n"
        "/limit — лимиты\n/unlimit user/pro/off — выдать/снять безлимит (админ)")


@router.message(Command("modes"))
async def cmd_modes(message: Message):
    ensure_user(message.from_user.id)
    await message.answer(
        "Режимы:\n• free — 30к токенов / 5ч\n• pro — 60к / 5ч\n• master — 130к / 5ч, рисует картинки\n\n"
        f"Апгрейд: {DAO_NICK}")


@router.message(Command("limit"))
async def cmd_limit(message: Message):
    uid = message.from_user.id
    ensure_user(uid)
    mode = user_mode(uid)
    ok, left = can_use(uid, mode)
    await message.answer(f"Режим: {mode}. Осталось: {left} токенов в окне 5 часов.")


@router.message(Command("unlimit"))
async def cmd_unlimit(message: Message):
    if message.from_user.id != int(DAO_ID):
        return
    args = (message.text or "").split()
    if len(args) < 3:
        await message.answer("Формат: /unlimit user/pro/off @ник")
        return
    _, mode, nick = args[0], args[1], args[2].lstrip("@")
    with db() as c:
        row = c.execute("SELECT id, unlimited FROM users WHERE username=?", (nick,)).fetchone()
    if not row:
        await message.answer("Пользователь не найден")
        return
    new_val = None if mode == "off" else mode
    with db() as c:
        c.execute("UPDATE users SET unlimited=? WHERE id=?", (new_val, row["id"]))
    await message.answer(f"Готово: {nick} -> {'безлимит ' + mode if new_val else 'безлимит снят'}")


class GlyphAI:
    def __init__(self):
        self.router = Router()
        self.router.message.register(self.handle_text, F.text & ~F.text.startswith("/"))

    async def handle_text(self, message: Message) -> None:
        log.info("HANDLER HIT: %s", (message.text or "")[:50])
        if not message.text:
            return
        uid = message.from_user.id
        ensure_user(uid, message.from_user.username)
        mode = user_mode(uid)
        try:
            result = await ask_ai(message)
        except Exception as error:
            log.exception("AI failed user=%s", uid)
            await self._say(message, f"Модель не ответила: {type(error).__name__}: {error}"[:900])
            return
        if isinstance(result, tuple):
            reply = result[0] or ""
            tokens = result[1] if len(result) > 1 and isinstance(result[1], int) else 0
        else:
            reply, tokens = result or "", 0
        if not isinstance(reply, str):
            reply = str(reply)

        if mode == "master" and reply.lstrip().startswith("{"):
            reply, image_prompt = parse_master(reply)
        else:
            image_prompt = None

        if image_prompt:
            try:
                img = await self.make_image(image_prompt)
                await message.answer_photo(img)
            except Exception:
                log.exception("image failed")
                await self._say(message, "Картинку нарисовать не смог.")

        if reply:
            for chunk in split_text(reply):
                await message.answer(chunk, parse_mode=None, disable_web_page_preview=True)

    async def make_image(self, prompt: str):
        import httpx
        url = AI_BASE_URL + "/images/generations"
        headers = {"Authorization": f"Bearer {AI_API_KEY}"}
        async with httpx.AsyncClient(timeout=ANSWER_TIMEOUT) as client:
            r = await client.post(url, json={"prompt": prompt, "model": "master"}, headers=headers)
            r.raise_for_status()
            img_url = r.json()["data"][0]["url"]
        # возвращаем файл-ссылку (или сохрани и верни BufferedInputFile)
        return img_url

    @staticmethod
    async def _say(message: Message, text: str) -> None:
        try:
            await message.answer(text[:4000], parse_mode=None)
        except Exception:
            log.exception("cannot reply")


ai_config = GlyphAI()
dp.include_router(router)
dp.include_router(ai_config.router)


async def main():
    init_db()
    log.info("Glyph started")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())

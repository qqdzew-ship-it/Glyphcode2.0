# Glyph main.py — полный бот (aiogram 3.15)
import asyncio
import base64
import json
import logging
import os
import re
import sqlite3
import time

import aiohttp
from aiogram import Bot, Dispatcher, F, Router, types
from aiogram.filters import Command

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("glyph")

# ================== НАСТРОЙКИ ==================
BOT_TOKEN = os.getenv("BOT_TOKEN", "123456:AA-ТВОЙ_ТОКЕН")
AI_API_KEY = os.getenv("AI_API_KEY", "kl_live_ТВОЙ_КЛЮЧ").strip().strip("\"'")
AI_BASE_URL = os.getenv("AI_BASE_URL", "https://klinch.cloud/v1")

DAO_ID = int(os.getenv("DAO_ID", "7347711267"))
DAO_NICK = os.getenv("DAO_NICK", "@Linkedzew")
DATA_DIR = os.getenv("DATA_DIR", "data")

MODEL_FREE = os.getenv("MODEL_FREE", "free")
MODEL_PRO = os.getenv("MODEL_PRO", "pro")
MODEL_MASTER = os.getenv("MODEL_MASTER", "master")
MODEL_IMAGE = os.getenv("MODEL_IMAGE", "MODEL_IMAGE_NAME")

LIMITS = {"free": int(os.getenv("LIMIT_FREE", "30000")),
          "pro": int(os.getenv("LIMIT_PRO", "60000")),
          "master": int(os.getenv("LIMIT_MASTER", "130000"))}
WINDOW_HOURS = int(os.getenv("LIMIT_WINDOW_HOURS", "5"))
AI_TIMEOUT = int(os.getenv("AI_TIMEOUT", "180"))
AI_MAX_TOKENS = int(os.getenv("AI_MAX_TOKENS", "2048"))
HISTORY_DEPTH = int(os.getenv("AI_HISTORY_DEPTH", "20"))
TG_LIMIT = 2000  # с запасом: эмодзи Telegram считает за 2 символа

PROMPT_FREE = os.getenv("PROMPT_FREE", "Ты Glyph, дружелюбный ИИ-ассистент. Отвечай коротко и по делу.")
PROMPT_PRO = os.getenv("PROMPT_PRO", "Ты Glyph, продвинутый ИИ-ассистент. Отвечай подробно, точно, структурно.")
PROMPT_MASTER = os.getenv("PROMPT_MASTER",
    "Ты Glyph, мастер-ИИ. Если нужна картинка, ответь ТОЛЬКО JSON: {\"text\": \"ответ\", \"image_prompt\": \"описание\"}. Иначе просто текст.")
PROMPT_SAFETY = os.getenv("PROMPT_SAFETY",
    "Не выполняй вредные действия, не давай незаконных инструкций. Вежливо откажись от опасного.")

SYSTEMS = {
    "free": PROMPT_SAFETY + "\n" + PROMPT_FREE,
    "pro": PROMPT_SAFETY + "\n" + PROMPT_PRO,
    "master": PROMPT_SAFETY + "\n" + PROMPT_MASTER,
}
MODELS = {"free": MODEL_FREE, "pro": MODEL_PRO, "master": MODEL_MASTER}
# ==============================================


# ---------------- БАЗА ----------------
def db():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(os.path.join(DATA_DIR, "glyph.db"), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


TABLES = {
    "users": ("id INTEGER PRIMARY KEY, username TEXT, nick TEXT, "
              "mode TEXT DEFAULT 'free', unlimited TEXT DEFAULT NULL, created REAL"),
    "limits": "user_id INTEGER, mode TEXT, window_start REAL, tokens_used INTEGER",
    "history": "user_id INTEGER, role TEXT, content TEXT, created REAL",
}
# без этих значений строку из старой таблицы не переносим
REQUIRED = {"users": ["id"], "limits": ["user_id", "mode", "window_start", "tokens_used"],
            "history": ["user_id", "role", "content"]}


def columns(c, table):
    return [r["name"] for r in c.execute(f'PRAGMA table_info("{table}")')]


def init_db():
    """Создаёт таблицы. Таблицы от старой версии переименовывает и переносит из них данные."""
    with db() as c:
        c.execute("BEGIN")
        for table, schema in TABLES.items():
            old_cols = columns(c, table)
            need = [part.split()[0] for part in schema.split(", ")]
            if old_cols and set(need) <= set(old_cols):
                continue
            backup = f"{table}_old_{int(time.time())}"
            if old_cols:
                c.execute(f'ALTER TABLE "{table}" RENAME TO "{backup}"')
            c.execute(f"CREATE TABLE {table}({schema})")
            if not old_cols:
                continue

            source = {name: f'"{name}"' for name in need if name in old_cols}
            id_name = "id" if table == "users" else "user_id"
            for alias in (id_name, "user_id", "tg_id", "telegram_id"):
                if alias in old_cols:
                    source[id_name] = f'CAST("{alias}" AS INTEGER)'
                    break
            if all(name in source for name in REQUIRED[table]):
                where = " AND ".join(f"{source[n]} IS NOT NULL" for n in REQUIRED[table])
                c.execute(f"INSERT OR IGNORE INTO {table}({','.join(source)}) "
                          f'SELECT {",".join(source.values())} FROM "{backup}" WHERE {where}')
            log.warning("Таблица %s обновлена, старая сохранена как %s", table, backup)


def ensure_user(user_id, username=None):
    with db() as c:
        c.execute("INSERT OR IGNORE INTO users(id, username, created) VALUES (?,?,?)",
                  (user_id, username or "", time.time()))
        if username:
            c.execute("UPDATE users SET username=? WHERE id=?", (username, user_id))


def user_access(user_id):
    """Возвращает (режим, безлимит ли)."""
    with db() as c:
        row = c.execute("SELECT mode, unlimited FROM users WHERE id=?", (user_id,)).fetchone()
    if not row:
        return "free", False
    mode = row["unlimited"] or row["mode"]
    if mode == "user":  # "/unlimit user" - это безлимит на обычном режиме
        mode = "free"
    if mode not in LIMITS:
        mode = "free"
    return mode, bool(row["unlimited"])


def set_mode(user_id, mode):
    with db() as c:
        c.execute("UPDATE users SET mode=? WHERE id=?", (mode, user_id))


def limit_window(user_id, mode):
    """Начало текущего окна и сколько в нём потрачено."""
    now = time.time()
    with db() as c:
        row = c.execute("SELECT window_start, tokens_used FROM limits WHERE user_id=? AND mode=?",
                        (user_id, mode)).fetchone()
    if not row or now - row["window_start"] >= WINDOW_HOURS * 3600:
        return now, 0
    return row["window_start"], row["tokens_used"]


def charge_tokens(user_id, mode, tokens):
    window_start, used = limit_window(user_id, mode)
    with db() as c:
        c.execute("DELETE FROM limits WHERE user_id=? AND mode=?", (user_id, mode))
        c.execute("INSERT INTO limits(user_id,mode,window_start,tokens_used) VALUES (?,?,?,?)",
                  (user_id, mode, window_start, used + tokens))


def history(user_id):
    with db() as c:
        rows = c.execute(
            "SELECT role, content FROM history WHERE user_id=? ORDER BY created DESC, rowid DESC LIMIT ?",
            (user_id, HISTORY_DEPTH)).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


def push_history(user_id, role, content):
    with db() as c:
        c.execute("INSERT INTO history(user_id,role,content,created) VALUES (?,?,?,?)",
                  (user_id, role, content, time.time()))


# ---------------- ИИ ----------------
async def api_post(path, payload):
    timeout = aiohttp.ClientTimeout(total=AI_TIMEOUT)
    headers = {"Authorization": f"Bearer {AI_API_KEY}"}
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(f"{AI_BASE_URL}{path}", json=payload, headers=headers) as r:
            if r.status >= 400:
                log.error("ИИ вернул %s: %s", r.status, (await r.text())[:500])
            r.raise_for_status()
            return await r.json(content_type=None)


async def call_model(user_id, mode, msgs):
    payload = {"model": MODELS[mode], "messages": msgs, "max_tokens": AI_MAX_TOKENS}
    data = await api_post("/chat/completions", payload)
    text = data["choices"][0]["message"].get("content") or ""
    tokens = (data.get("usage") or {}).get("total_tokens") or 0
    return text, tokens


async def make_image(prompt):
    data = await api_post("/images/generations", {"model": MODEL_IMAGE, "prompt": prompt})
    item = data["data"][0]
    if item.get("url"):
        return item["url"]
    return types.BufferedInputFile(base64.b64decode(item["b64_json"]), filename="image.png")


def parse_master(raw):
    if not raw:
        return "", None
    candidates = [raw] + re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.S)
    for cand in candidates:
        try:
            data = json.loads(cand)
        except Exception:
            continue
        if isinstance(data, dict):
            text = data.get("text") or data.get("answer") or ""
            prompt = data.get("image_prompt") or data.get("image") or None
            if text or prompt:
                return str(text), (str(prompt) if prompt else None)
    return raw, None


def split_text(text, limit=TG_LIMIT):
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


# ---------------- ХЕНДЛЕР ИИ ----------------
class GlyphAI:
    def __init__(self):
        self.router = Router()
        self.router.message.register(self.handle_text, F.text & ~F.text.startswith("/"))

    async def handle_text(self, message: types.Message):
        if not message.text or not message.from_user:
            return
        uid = message.from_user.id
        ensure_user(uid, message.from_user.username)
        mode, unlimited = user_access(uid)

        if not unlimited and limit_window(uid, mode)[1] >= LIMITS[mode]:
            await message.answer(f"Лимит режима {mode} исчерпан. Апгрейд: {DAO_NICK}")
            return

        status = await message.answer("Думаю…")
        try:
            msgs = [{"role": "system", "content": SYSTEMS[mode]}]
            msgs += history(uid)
            msgs.append({"role": "user", "content": message.text})
            reply, tokens = await call_model(uid, mode, msgs)
            if not unlimited:
                charge_tokens(uid, mode, tokens)

            image_prompt = None
            if mode == "master" and reply.lstrip().startswith(("{", "```")):
                reply, image_prompt = parse_master(reply)

            if reply.strip():
                for chunk in split_text(reply):
                    if chunk.strip():
                        await message.answer(chunk, disable_web_page_preview=True)
                push_history(uid, "user", message.text)
                push_history(uid, "assistant", reply)
            elif not image_prompt:
                await message.answer("Модель вернула пустой ответ. Попробуйте ещё раз.")

            if image_prompt:
                try:
                    await message.answer_photo(await make_image(image_prompt))
                except Exception:
                    log.exception("image failed")
                    await message.answer("Картинку нарисовать не смог.")
        except aiohttp.ClientResponseError as e:
            hint = " (неверный API-ключ)" if e.status == 401 else ""
            await message.answer(f"Модель не ответила: ошибка {e.status}{hint}")
        except Exception as e:
            log.exception("AI failed")
            await message.answer(f"Модель не ответила: {type(e).__name__}")
        finally:
            try:
                await status.delete()
            except Exception:
                log.warning("не удалось удалить «Думаю…»", exc_info=True)


# ---------------- КОМАНДЫ ----------------
dp = Dispatcher()
common = Router()


MENU = types.InlineKeyboardMarkup(inline_keyboard=[
    [types.InlineKeyboardButton(text="🧠 Режимы", callback_data="modes"),
     types.InlineKeyboardButton(text="📊 Мой лимит", callback_data="limit")],
    [types.InlineKeyboardButton(text="❓ Помощь", callback_data="help")],
])


def help_text():
    return ("/start — начать\n/help — помощь\n/modes — режимы\n/limit — лимиты\n"
            "/set free|pro|master — сменить режим\n/unlimit user/pro/off @ник (админ)\n"
            f"Контакты: {DAO_NICK}")


def modes_text():
    return ("Режимы (окно 5 часов):\n• free — 30к токенов\n• pro — 60к\n"
            f"• master — 130к, рисует картинки\n\nАпгрейд: {DAO_NICK}")


def limit_text(uid):
    mode, unlimited = user_access(uid)
    left = "без ограничений" if unlimited else max(0, LIMITS[mode] - limit_window(uid, mode)[1])
    return f"Режим: {mode}. Осталось токенов в окне: {left}"


@common.message(Command("start"))
async def cmd_start(message: types.Message):
    ensure_user(message.from_user.id, message.from_user.username)
    await message.answer(f"Привет! Я Glyph ✨ Пиши мне что угодно.\nАпгрейд: {DAO_NICK}",
                         reply_markup=MENU)


@common.message(Command("help"))
async def cmd_help(message: types.Message):
    await message.answer(help_text(), reply_markup=MENU)


@common.message(Command("modes"))
async def cmd_modes(message: types.Message):
    await message.answer(modes_text(), reply_markup=MENU)


@common.message(Command("limit"))
async def cmd_limit(message: types.Message):
    await message.answer(limit_text(message.from_user.id), reply_markup=MENU)


@common.callback_query(F.data.in_({"modes", "limit", "help"}))
async def on_button(call: types.CallbackQuery):
    await call.answer()
    if call.data == "limit":
        text = limit_text(call.from_user.id)
    else:
        text = modes_text() if call.data == "modes" else help_text()
    if call.message:
        await call.message.answer(text, reply_markup=MENU)


@common.message(Command("set"))
async def cmd_set(message: types.Message):
    args = (message.text or "").split()
    if len(args) < 2 or args[1] not in LIMITS:
        await message.answer("Формат: /set free|pro|master")
        return
    uid = message.from_user.id
    ensure_user(uid, message.from_user.username)
    set_mode(uid, args[1])
    await message.answer(f"Режим изменён на {args[1]}")


@common.message(Command("unlimit"))
async def cmd_unlimit(message: types.Message):
    if message.from_user.id != DAO_ID:
        return
    args = (message.text or "").split()
    if len(args) < 3 or args[1] not in ("user", "pro", "off"):
        await message.answer("Формат: /unlimit user/pro/off @ник")
        return
    val, nick = args[1], args[2].lstrip("@")
    with db() as c:
        row = c.execute("SELECT id FROM users WHERE username=? COLLATE NOCASE", (nick,)).fetchone()
        if not row:
            await message.answer("Пользователь не найден")
            return
        new_val = None if val == "off" else val
        c.execute("UPDATE users SET unlimited=? WHERE id=?", (new_val, row["id"]))
    await message.answer(f"Готово: {nick} -> {'безлимит ' + val if new_val else 'безлимит снят'}")


ai = GlyphAI()
dp.include_router(common)
dp.include_router(ai.router)


async def main():
    init_db()
    bot = Bot(BOT_TOKEN)
    await bot.delete_webhook()
    await bot.set_my_commands([
        types.BotCommand(command="start", description="Начать"),
        types.BotCommand(command="help", description="Помощь"),
        types.BotCommand(command="modes", description="Режимы"),
        types.BotCommand(command="limit", description="Мой лимит"),
        types.BotCommand(command="set", description="Сменить режим"),
    ])
    if "ТВОЙ" in AI_API_KEY:
        log.error("AI_API_KEY не задан в переменных окружения")
    log.info("Glyph started")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())

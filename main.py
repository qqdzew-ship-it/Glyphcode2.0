# Glyph main.py — полный бот (aiogram 3.15)
import asyncio
import base64
import html
import json
import logging
import os
import re
import shutil
import sqlite3
import time

import aiohttp
from aiogram import Bot, Dispatcher, F, Router, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("glyph")

# ================== НАСТРОЙКИ ==================
BOT_TOKEN = os.getenv("BOT_TOKEN", "123456:AA-ТВОЙ_ТОКЕН")
AI_API_KEY = os.getenv("AI_API_KEY", "ТВОЙ_КЛЮЧ").strip().strip("\"'")
AI_BASE_URL = os.getenv("AI_BASE_URL", "").strip().strip("\"'").rstrip("/")
# пустой или старый адрес без api. заменяем на правильный
if not AI_BASE_URL or "//klinch.cloud" in AI_BASE_URL:
    AI_BASE_URL = "https://api.klinch.cloud/v1"
elif AI_BASE_URL.endswith("api.klinch.cloud"):
    AI_BASE_URL += "/v1"

DAO_ID = int(os.getenv("DAO_ID", "7347711267"))
DAO_NICK = os.getenv("DAO_NICK", "@Linkedzew")
DAO_URL = f"https://t.me/{DAO_NICK.lstrip('@')}"


def pick_data_dir():
    """Где хранить базу: DATA_DIR, постоянный диск хостинга или папка data рядом с ботом."""
    custom = os.getenv("DATA_DIR") or os.getenv("RAILWAY_VOLUME_MOUNT_PATH")
    if custom:
        return custom
    if os.path.isdir("/data") and os.access("/data", os.W_OK):
        return "/data"
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


DATA_DIR = pick_data_dir()



def env_model(name, default):
    """Имя модели из переменной. Заглушки вроде free или <имя> не считаются."""
    value = os.getenv(name, "").strip().strip("\"'")
    if not value or value.startswith("<") or value in ("free", "pro", "master", "MODEL_IMAGE_NAME"):
        return default
    return value


MODEL_FREE = env_model("MODEL_FREE", "gemini-3.8-flash")
MODEL_PRO = env_model("MODEL_PRO", "gpt-6.2-sol")
MODEL_MASTER = env_model("MODEL_MASTER", "claude-opus-5-5")
MODEL_IMAGE = env_model("MODEL_IMAGE", "")

# ЦЕНЫ — впиши свои, например "199 ₽ / месяц"
PRICE_PRO = os.getenv("PRICE_PRO", "цену уточняйте в ЛС")
PRICE_MASTER = os.getenv("PRICE_MASTER", "цену уточняйте в ЛС")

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

PROMPT_IDENTITY = "Тебя зовут Glyph. Тебя создал и обучил Dzewio."

SYSTEMS = {
    "free": PROMPT_IDENTITY + "\n" + PROMPT_SAFETY + "\n" + PROMPT_FREE,
    "pro": PROMPT_IDENTITY + "\n" + PROMPT_SAFETY + "\n" + PROMPT_PRO,
    "master": PROMPT_IDENTITY + "\n" + PROMPT_SAFETY + "\n" + PROMPT_MASTER,
}
MODELS = {"free": MODEL_FREE, "pro": MODEL_PRO, "master": MODEL_MASTER}
ORDER = {"free": 0, "pro": 1, "master": 2}
MODE_NAMES = {"free": "🌱 Free", "pro": "⚡ Pro", "master": "👑 Master"}

RANKS = {"creator": "👑 Создатель", "admin": "🛠 Тех.админ",
         "support": "🎧 Поддержка", "user": "👤 Пользователь"}
RANK_WORDS = {"поддержка": "support", "support": "support",
              "админ": "admin", "тех.админ": "admin", "техадмин": "admin", "admin": "admin",
              "юзер": "user", "пользователь": "user", "user": "user"}
ADMIN_RANKS = ("creator", "admin")             # промокоды и разбор заявок
STAFF_RANKS = ("creator", "admin", "support")  # уведомления и /tab
# ==============================================


# ---------------- БАЗА ----------------
def db():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(os.path.join(DATA_DIR, "glyph.db"), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


TABLES = {
    "users": ("id INTEGER PRIMARY KEY, username TEXT, nick TEXT, "
              "mode TEXT DEFAULT 'free', unlimited TEXT DEFAULT NULL, created REAL, "
              "rank TEXT DEFAULT 'user', access TEXT DEFAULT 'free', "
              "access_until REAL DEFAULT NULL, registered REAL DEFAULT NULL"),
    "limits": "user_id INTEGER, mode TEXT, window_start REAL, tokens_used INTEGER",
    "history": "user_id INTEGER, role TEXT, content TEXT, created REAL",
}
EXTRA_TABLES = (
    "CREATE TABLE IF NOT EXISTS promos(code TEXT PRIMARY KEY, mode TEXT, days INTEGER, uses_left INTEGER)",
    "CREATE TABLE IF NOT EXISTS promo_used(code TEXT, user_id INTEGER, PRIMARY KEY(code, user_id))",
    "CREATE TABLE IF NOT EXISTS tickets(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, "
    "text TEXT, status TEXT DEFAULT 'open', created REAL)",
    "CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)",
)
# без этих значений строку из старой таблицы не переносим
REQUIRED = {"users": ["id"], "limits": ["user_id", "mode", "window_start", "tokens_used"],
            "history": ["user_id", "role", "content"]}


def columns(c, table):
    return [r["name"] for r in c.execute(f'PRAGMA table_info("{table}")')]


def init_db():
    """Создаёт таблицы. Таблицы от старой версии переименовывает и переносит из них данные."""
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, "glyph.db")
    old_path = os.path.abspath(os.path.join("data", "glyph.db"))  # где база лежала раньше
    if not os.path.exists(path) and os.path.exists(old_path):
        shutil.copy2(old_path, path)
    log.info("База данных: %s", os.path.abspath(path))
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
        for sql in EXTRA_TABLES:
            c.execute(sql)


def ensure_user(user_id, username=None):
    with db() as c:
        c.execute("INSERT OR IGNORE INTO users(id, username, created) VALUES (?,?,?)",
                  (user_id, username or "", time.time()))
        if username:
            c.execute("UPDATE users SET username=? WHERE id=?", (username, user_id))


def get_user(user_id):
    with db() as c:
        return c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()


def find_user(username):
    with db() as c:
        return c.execute("SELECT * FROM users WHERE username=? COLLATE NOCASE",
                         (username.lstrip("@"),)).fetchone()


def rank_of(user_id):
    if user_id == DAO_ID:
        return "creator"
    row = get_user(user_id)
    rank = row["rank"] if row else "user"
    return rank if rank in ("admin", "support") else "user"


def staff_ids(ranks):
    with db() as c:
        rows = c.execute("SELECT id, rank FROM users WHERE rank IN ('admin','support')").fetchall()
    ids = {r["id"] for r in rows if r["rank"] in ranks}
    if "creator" in ranks:
        ids.add(DAO_ID)
    return ids


def access_level(user_id):
    """Самый высокий режим, который пользователю доступен (куплен или по промо)."""
    if user_id == DAO_ID:
        return "master"
    row = get_user(user_id)
    if not row:
        return "free"
    level = "free"
    if row["access"] in ORDER and not (row["access_until"] and row["access_until"] < time.time()):
        level = row["access"]
    if row["unlimited"] in ORDER and ORDER[row["unlimited"]] > ORDER[level]:
        level = row["unlimited"]
    return level


def grant_access(user_id, mode, days):
    """Выдаёт доступ на days дней. Тот же режим продлевает. False — уже есть доступ выше или вечный."""
    row, current = get_user(user_id), access_level(user_id)
    if ORDER[current] > ORDER[mode]:
        return False
    start = time.time()
    if current == mode:
        if not row["access_until"]:
            return False
        start = row["access_until"]
    with db() as c:
        c.execute("UPDATE users SET access=?, access_until=?, mode=? WHERE id=?",
                  (mode, start + days * 86400, mode, user_id))
    return True


def user_access(user_id):
    """Возвращает (режим, безлимит ли). Безлимит не мешает менять режим."""
    row = get_user(user_id)
    creator = user_id == DAO_ID
    if not row:
        return "free", creator
    mode = row["mode"] if row["mode"] in LIMITS else "free"
    allowed = access_level(user_id)
    if ORDER[mode] > ORDER[allowed]:
        mode = allowed
    return mode, creator or bool(row["unlimited"])


def get_setting(key, default=None):
    with db() as c:
        row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key, value):
    with db() as c:
        c.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, value))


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
LAST_ERROR = ""  # подробности последней ошибки, их видит только создатель
# что искать в названиях моделей, по порядку предпочтения
PREFERRED = {"free": ("flash", "haiku", "mini", "luna"),
             "pro": ("sonnet", "sol", "gpt", "gemini"),
             "master": ("opus", "argon", "sol", "sonnet")}
NOT_CHAT = ("image", "banana", "dall", "embed", "whisper", "tts", "audio", "video", "rerank", "moderation")


async def list_models():
    timeout = aiohttp.ClientTimeout(total=30)
    headers = {"Authorization": f"Bearer {AI_API_KEY}"}
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(f"{AI_BASE_URL}/models", headers=headers) as r:
            r.raise_for_status()
            data = await r.json(content_type=None)
    return [m["id"] for m in data["data"]]


def pick_models(names):
    """Оставляет заданные модели, если они есть в списке, иначе подбирает похожие."""
    global MODEL_IMAGE
    chat = [n for n in names if not any(w in n.lower() for w in NOT_CHAT)]
    if chat:
        for mode, words in PREFERRED.items():
            if MODELS[mode] not in names:
                MODELS[mode] = next((n for w in words for n in chat if w in n.lower()), chat[0])
    if MODEL_IMAGE not in names:
        MODEL_IMAGE = next((n for n in names if any(w in n.lower() for w in ("image", "banana", "dall"))),
                           MODEL_IMAGE)


async def setup_models():
    try:
        pick_models(await list_models())
    except Exception:
        log.exception("не получил список моделей, использую названия по умолчанию")
    for mode in MODELS:
        MODELS[mode] = get_setting(f"model:{mode}", MODELS[mode])
    log.info("Адрес: %s | модели: %s | картинки: %s", AI_BASE_URL, MODELS, MODEL_IMAGE or "нет")


async def api_post(path, payload):
    timeout = aiohttp.ClientTimeout(total=AI_TIMEOUT)
    headers = {"Authorization": f"Bearer {AI_API_KEY}"}
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(f"{AI_BASE_URL}{path}", json=payload, headers=headers) as r:
            if r.status >= 400:
                global LAST_ERROR
                body = (await r.text())[:500]
                LAST_ERROR = f"{AI_BASE_URL}{path}\nмодель: {payload.get('model')}\nответ: {body}"
                log.error("ИИ вернул %s: %s", r.status, LAST_ERROR)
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
        if get_setting("assistant", "on") == "off":
            await message.answer("⏸ Ассистент временно выключен.")
            return
        mode, unlimited = user_access(uid)

        if not unlimited and limit_window(uid, mode)[1] >= LIMITS[mode]:
            await message.answer(
                f"⛔ Пятичасовой лимит {fmt(LIMITS[mode])} токенов исчерпан.",
                reply_markup=kb([btn("🛒 Магазин", "shop", "success")]))
            return

        status = await message.answer("✨ Думаю…")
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
            hint = {401: " (неверный API-ключ)",
                    404: " (неверный адрес или название модели)"}.get(e.status, "")
            details = f"\n\n{LAST_ERROR}" if uid == DAO_ID else ""
            await message.answer(f"Модель не ответила: ошибка {e.status}{hint}{details}")
        except Exception as e:
            log.exception("AI failed")
            await message.answer(f"Модель не ответила: {type(e).__name__}")
        finally:
            try:
                await status.delete()
            except Exception:
                log.warning("не удалось удалить «Думаю…»", exc_info=True)


# ---------------- КНОПКИ И ТЕКСТЫ ----------------
def fmt(n):
    return f"{n:,}".replace(",", " ")


def btn(text, data=None, style=None, url=None):
    # style: primary (синяя), success (зелёная), danger (красная) — Bot API 9.4
    extra = {"style": style} if style else {}
    return types.InlineKeyboardButton(text=text, callback_data=data, url=url, **extra)


def kb(*rows):
    return types.InlineKeyboardMarkup(inline_keyboard=list(rows))


def main_menu(uid):
    rows = [
        [btn("🧠 Режимы", "modes", "primary"), btn("📊 Мой лимит", "limit", "primary")],
        [btn("🛒 Магазин", "shop", "success"), btn("🎁 Промокод", "promo", "success")],
        [btn("🎧 Поддержка", "support"), btn("❓ Помощь", "help")],
    ]
    if rank_of(uid) in STAFF_RANKS:
        rows.append([btn("📋 Таблица", "tab", "danger")])
    return kb(*rows)


BOTTOM_MENU = types.ReplyKeyboardMarkup(
    keyboard=[[types.KeyboardButton(text="🏠 Меню"), types.KeyboardButton(text="📊 Лимит")],
              [types.KeyboardButton(text="🛒 Магазин"), types.KeyboardButton(text="🎧 Поддержка")]],
    resize_keyboard=True, is_persistent=True)

BACK = [btn("⬅️ В меню", "menu")]


def menu_text():
    return "✨ <b>Glyph</b> — главное меню\n\nПиши мне что угодно или выбери раздел 👇"


def help_text(uid):
    text = ("❓ <b>Помощь</b>\n\n"
            "📝 <code>/start Ник @юз</code> — регистрация\n"
            "🧠 /modes — режимы\n📊 /limit — мой лимит\n"
            "🔁 <code>/set free|pro|master</code> — сменить режим\n"
            "🛒 /shop — магазин\n🎁 <code>/promo КОД</code> — промокод\n"
            "🎧 <code>/support текст</code> — поддержка")
    rank = rank_of(uid)
    if rank in STAFF_RANKS:
        text += "\n\n<b>Для команды</b>\n📋 /tab — зарегистрированные"
    if rank in ADMIN_RANKS:
        text += ("\n🎟 <code>/promo new КОД pro дни штуки</code>\n🗑 <code>/promo del КОД</code>\n"
                 "📃 /promo list\n📨 /tickets — заявки\n✉️ <code>/answer номер текст</code>")
    if rank == "creator":
        text += ("\n🏅 <code>/rang @юз поддержка|админ|юзер</code>\n"
                 "💎 <code>/give @юз pro|master дни</code> — выдать после оплаты\n"
                 "♾ <code>/unlimit user|pro|off @юз</code>\n💾 /backup — копия базы\n🤖 /aimodels — модели по ключу"
                 "\n🔀 <code>/remodel Glyph-master-0.1 модель</code>\n⏯ /assistant_off и /assistant_on")
    return text


def modes_text():
    return ("🧠 <b>Режимы Glyph</b>\n\n"
            f"🌱 <b>Free</b>\nПятичасовой лимит {fmt(LIMITS['free'])} токенов\n\n"
            f"⚡ <b>Pro</b>\nПятичасовой лимит {fmt(LIMITS['pro'])} токенов\n\n"
            f"👑 <b>Master</b>\nПятичасовой лимит {fmt(LIMITS['master'])} токенов, рисует картинки")


def modes_kb(uid):
    current, allowed = user_access(uid)[0], access_level(uid)
    row = []
    for mode, name in MODE_NAMES.items():
        locked = ORDER[mode] > ORDER[allowed]
        label = ("✅ " if mode == current else "🔒 " if locked else "") + name
        row.append(btn(label, f"set:{mode}", "success" if mode == current else None))
    return kb(row, [btn("🛒 Магазин", "shop", "primary")], BACK)


def limit_text(uid):
    mode, unlimited = user_access(uid)
    if unlimited:
        return f"📊 <b>Мой лимит</b>\n\nРежим: {MODE_NAMES[mode]}\n♾ Без ограничений"
    left = max(0, LIMITS[mode] - limit_window(uid, mode)[1])
    filled = min(10, round(10 * left / max(1, LIMITS[mode])))
    return (f"📊 <b>Мой лимит</b>\n\nРежим: {MODE_NAMES[mode]}\n"
            f"Пятичасовой лимит {fmt(LIMITS[mode])} токенов\n\n"
            f"{'🟩' * filled}{'⬜' * (10 - filled)}\nОсталось: <b>{fmt(left)}</b> токенов")


def shop_text():
    return ("🛒 <b>Магазин Glyph</b>\n\n"
            f"⚡ <b>Pro</b> — {html.escape(PRICE_PRO)}\n"
            f"Пятичасовой лимит {fmt(LIMITS['pro'])} токенов\n\n"
            f"👑 <b>Master</b> — {html.escape(PRICE_MASTER)}\n"
            f"Пятичасовой лимит {fmt(LIMITS['master'])} токенов + картинки\n\n"
            f"💬 Доступ к моделям покупается в ЛС у {html.escape(DAO_NICK)}")


def shop_kb():
    return kb([btn("⚡ Запрос на Pro", "buy:pro", "success"),
               btn("👑 Запрос на Master", "buy:master", "success")],
              [btn(f"💬 Написать {DAO_NICK}", url=DAO_URL)], BACK)


PROMO_HINT = "🎁 <b>Промокод</b>\n\nОтправь: <code>/promo КОД</code>"
SUPPORT_HINT = "🎧 <b>Поддержка</b>\n\nОпиши проблему одним сообщением:\n<code>/support твой текст</code>"


def tab_text():
    with db() as c:
        rows = c.execute("SELECT * FROM users WHERE registered IS NOT NULL ORDER BY registered").fetchall()
    if not rows:
        return "📋 Пока никто не зарегистрировался."
    lines = [f"📋 <b>Зарегистрированные: {len(rows)}</b>\n"]
    for i, r in enumerate(rows, 1):
        lines.append(f"{i}. <code>{r['id']}</code> · {html.escape(r['nick'] or '—')} · "
                     f"@{html.escape(r['username'] or '—')} · {RANKS[rank_of(r['id'])]}")
    return "\n".join(lines)


async def send_long(message, text, markup=None):
    chunks = split_text(text)  # режет по строкам, HTML-теги не ломаются
    for i, chunk in enumerate(chunks):
        await message.answer(chunk, parse_mode="HTML",
                             reply_markup=markup if i == len(chunks) - 1 else None)


async def notify(bot, ids, text, markup=None):
    for chat_id in ids:
        try:
            await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)
        except Exception:
            log.warning("не смог написать %s (он не запускал бота?)", chat_id)


# ---------------- КОМАНДЫ ----------------
dp = Dispatcher()
common = Router()


def touch(event):
    ensure_user(event.from_user.id, event.from_user.username)
    return event.from_user.id


def args_of(message):
    return (message.text or "").split()


# ловит и "/start Ник @юз", и "/start-Ник-@юз"
@common.message(F.text.regexp(r"^/start(?![A-Za-z0-9_])"))
async def cmd_start(message: types.Message):
    uid = touch(message)
    rest = re.sub(r"^/start(@\w+)?", "", message.text).strip(" -")
    user = get_user(uid)

    if rest:
        match = re.fullmatch(r"(.{1,32}?)[\s\-]+@(\w{4,32})", rest)
        username = message.from_user.username
        if not match:
            await message.answer("Формат: <code>/start Ник @юз</code>", parse_mode="HTML")
            return
        if not username or match[2].lower() != username.lower():
            await message.answer("Укажи свой настоящий @юз из Telegram. Если его нет, задай в настройках.")
            return
        nick = match[1].strip()
        with db() as c:
            c.execute("UPDATE users SET nick=?, registered=COALESCE(registered, ?) WHERE id=?",
                      (nick, time.time(), uid))
        await message.answer(f"✅ <b>{html.escape(nick)}</b>, ты зарегистрирован!",
                             parse_mode="HTML", reply_markup=BOTTOM_MENU)
    elif not user["registered"]:
        example = f"/start Ник @{message.from_user.username or 'юз'}"
        await message.answer("👋 Привет! Я <b>Glyph</b> ✨\n\nДля регистрации отправь:\n"
                             f"<code>{html.escape(example)}</code>",
                             parse_mode="HTML", reply_markup=BOTTOM_MENU)
    else:
        await message.answer("👋 С возвращением!", reply_markup=BOTTOM_MENU)
    await message.answer(menu_text(), parse_mode="HTML", reply_markup=main_menu(uid))


@common.message(F.text == "🏠 Меню")
@common.message(Command("menu"))
async def cmd_menu(message: types.Message):
    uid = touch(message)
    await message.answer(menu_text(), parse_mode="HTML", reply_markup=main_menu(uid))


@common.message(Command("help"))
async def cmd_help(message: types.Message):
    uid = touch(message)
    await message.answer(help_text(uid), parse_mode="HTML", reply_markup=main_menu(uid))


@common.message(Command("modes"))
async def cmd_modes(message: types.Message):
    uid = touch(message)
    await message.answer(modes_text(), parse_mode="HTML", reply_markup=modes_kb(uid))


@common.message(F.text == "📊 Лимит")
@common.message(Command("limit"))
async def cmd_limit(message: types.Message):
    uid = touch(message)
    await message.answer(limit_text(uid), parse_mode="HTML", reply_markup=kb(BACK))


@common.message(F.text == "🛒 Магазин")
@common.message(Command("shop"))
async def cmd_shop(message: types.Message):
    touch(message)
    await message.answer(shop_text(), parse_mode="HTML", reply_markup=shop_kb())


@common.message(Command("tab"))
async def cmd_tab(message: types.Message):
    if rank_of(touch(message)) not in STAFF_RANKS:
        await message.answer("⛔ Таблица доступна только команде.")
        return
    await send_long(message, tab_text())


@common.message(Command("set"))
async def cmd_set(message: types.Message):
    uid = touch(message)
    args = args_of(message)
    if len(args) < 2 or args[1] not in LIMITS:
        await message.answer(modes_text(), parse_mode="HTML", reply_markup=modes_kb(uid))
        return
    if ORDER[args[1]] > ORDER[access_level(uid)]:
        await message.answer("🔒 Этот режим нужно купить.", reply_markup=shop_kb())
        return
    set_mode(uid, args[1])
    await message.answer(f"✅ Режим: {MODE_NAMES[args[1]]}")


@common.message(Command("rang"))
async def cmd_rang(message: types.Message):
    if message.from_user.id != DAO_ID:
        return
    args = args_of(message)
    rank = RANK_WORDS.get(args[2].lower().strip("()")) if len(args) == 3 else None
    if not rank:
        await message.answer("Формат: /rang @юз поддержка|админ|юзер")
        return
    row = find_user(args[1])
    if not row or row["id"] == DAO_ID:
        await message.answer("Пользователь не найден (он должен запустить бота) или это создатель.")
        return
    with db() as c:
        c.execute("UPDATE users SET rank=? WHERE id=?", (rank, row["id"]))
    await message.answer(f"✅ {args[1]} → {RANKS[rank]}")
    await notify(message.bot, [row["id"]], f"🏅 Твой ранг: <b>{RANKS[rank]}</b>")


@common.message(Command("give"))
async def cmd_give(message: types.Message):
    if message.from_user.id != DAO_ID:
        return
    args = args_of(message)
    if len(args) != 4 or args[2] not in ("pro", "master") or not re.fullmatch(r"[1-9]\d{0,3}", args[3]):
        await message.answer("Формат: /give @юз pro|master дни")
        return
    row = find_user(args[1])
    if not row:
        await message.answer("Пользователь не найден")
        return
    if not grant_access(row["id"], args[2], int(args[3])):
        await message.answer("У него уже есть доступ выше или бессрочный.")
        return
    await message.answer("✅ Доступ выдан")
    await notify(message.bot, [row["id"]],
                 f"💎 Тебе открыт режим <b>{MODE_NAMES[args[2]]}</b> на {args[3]} дн.")


@common.message(Command("unlimit"))
async def cmd_unlimit(message: types.Message):
    if message.from_user.id != DAO_ID:
        return
    args = args_of(message)
    if len(args) < 3 or args[1] not in ("user", "pro", "off"):
        await message.answer("Формат: /unlimit user/pro/off @ник")
        return
    val, row = args[1], find_user(args[2])
    if not row:
        await message.answer("Пользователь не найден")
        return
    with db() as c:
        c.execute("UPDATE users SET unlimited=? WHERE id=?", (None if val == "off" else val, row["id"]))
        if val == "pro" and row["mode"] != "master":
            c.execute("UPDATE users SET mode='pro' WHERE id=?", (row["id"],))
    await message.answer(f"✅ {args[2]} → {'безлимит снят' if val == 'off' else 'безлимит ' + val}")


@common.message(Command("backup"))
async def cmd_backup(message: types.Message):
    if message.from_user.id != DAO_ID or message.chat.type != "private":
        return
    copy_path = os.path.join(DATA_DIR, "backup.db")
    source, target = db(), sqlite3.connect(copy_path)
    source.backup(target)
    source.close()
    target.close()
    await message.answer_document(types.FSInputFile(copy_path, filename="glyph.db"),
                                  caption="💾 Копия базы")
    os.remove(copy_path)


@common.message(Command("aimodels"))
async def cmd_aimodels(message: types.Message):
    """Список названий моделей, доступных по ключу."""
    if message.from_user.id != DAO_ID:
        return
    try:
        names = "\n".join(await list_models())
    except Exception as e:
        log.exception("models failed")
        await message.answer(f"Не получил список ({type(e).__name__}). Названия есть в кабинете Klinch, раздел Models.")
        return
    current = "Сейчас: " + ", ".join(f"{k}={v}" for k, v in MODELS.items())
    for chunk in split_text(f"{current}\n\nДоступные модели:\n{names}"):
        await message.answer(chunk)


# ---------------- ПРОМОКОДЫ ----------------
def redeem(uid, code):
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        promo = c.execute("SELECT * FROM promos WHERE code=? AND uses_left>0", (code,)).fetchone()
        if not promo:
            return "❌ Промокод не найден или закончился."
        if c.execute("SELECT 1 FROM promo_used WHERE code=? AND user_id=?", (code, uid)).fetchone():
            return "❌ Ты уже активировал этот промокод."
    if not grant_access(uid, promo["mode"], promo["days"]):
        return "ℹ️ У тебя уже есть такой доступ или выше."
    with db() as c:
        c.execute("INSERT INTO promo_used(code,user_id) VALUES (?,?)", (code, uid))
        c.execute("UPDATE promos SET uses_left=uses_left-1 WHERE code=?", (code,))
    return f"🎉 Открыт режим {MODE_NAMES[promo['mode']]} на {promo['days']} дн.!"


@common.message(Command("promo"))
async def cmd_promo(message: types.Message):
    uid = touch(message)
    args = args_of(message)[1:]
    if not args:
        await message.answer(PROMO_HINT, parse_mode="HTML")
        return
    action = args[0].lower()
    if action not in ("new", "del", "list"):
        await message.answer(redeem(uid, args[0].upper()))
        return
    if rank_of(uid) not in ADMIN_RANKS:
        await message.answer("⛔ Управлять промокодами может тех.админ или создатель.")
        return
    if action == "list":
        with db() as c:
            rows = c.execute("SELECT * FROM promos").fetchall()
        text = "\n".join(f"{r['code']} · {r['mode']} · {r['days']} дн. · осталось {r['uses_left']}"
                         for r in rows) or "Промокодов нет."
        for chunk in split_text(text):
            await message.answer(chunk)
        return
    if action == "del" and len(args) == 2:
        with db() as c:
            c.execute("DELETE FROM promos WHERE code=?", (args[1].upper(),))
        await message.answer("🗑 Удалён")
        return
    number = r"[1-9]\d{0,3}"
    if (action == "new" and len(args) == 5 and args[2] in ("pro", "master")
            and re.fullmatch(number, args[3]) and re.fullmatch(number, args[4])):
        code = args[1].upper()
        try:
            with db() as c:
                c.execute("INSERT INTO promos VALUES (?,?,?,?)", (code, args[2], int(args[3]), int(args[4])))
        except sqlite3.IntegrityError:
            await message.answer("Такой код уже есть.")
            return
        await message.answer(f"🎟 Создан: <code>{html.escape(code)}</code>", parse_mode="HTML")
        return
    await message.answer("Формат: /promo new КОД pro|master дни штуки\n/promo del КОД\n/promo list")


# ---------------- ПОДДЕРЖКА ----------------
def ticket_kb(ticket_id):
    return kb([btn("✅ Решено", f"tk:done:{ticket_id}", "success"),
               btn("❌ Отклонить", f"tk:no:{ticket_id}", "danger")])


def ticket_text(t):
    u = get_user(t["user_id"])
    return (f"📨 <b>Заявка №{t['id']}</b>\nОт: {html.escape((u and u['nick']) or '—')} "
            f"@{html.escape((u and u['username']) or '—')} (<code>{t['user_id']}</code>)\n\n"
            f"{html.escape(t['text'])}")


def get_ticket(ticket_id):
    with db() as c:
        return c.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()


def close_ticket(ticket_id, status):
    with db() as c:
        return c.execute("UPDATE tickets SET status=? WHERE id=? AND status='open'",
                         (status, ticket_id)).rowcount == 1


@common.message(F.text == "🎧 Поддержка")
@common.message(Command("support"))
async def cmd_support(message: types.Message):
    uid = touch(message)
    parts = message.text.split(maxsplit=1)
    if not message.text.startswith("/") or len(parts) < 2:
        await message.answer(SUPPORT_HINT, parse_mode="HTML")
        return
    with db() as c:
        if c.execute("SELECT COUNT(*) FROM tickets WHERE user_id=? AND status='open'",
                     (uid,)).fetchone()[0] >= 3:
            await message.answer("У тебя уже 3 открытые заявки, дождись ответа.")
            return
        tid = c.execute("INSERT INTO tickets(user_id,text,created) VALUES (?,?,?)",
                        (uid, parts[1][:1500], time.time())).lastrowid
    await message.answer(f"✅ Заявка №{tid} отправлена.")
    text = ticket_text(get_ticket(tid))
    admins = staff_ids(ADMIN_RANKS)
    await notify(message.bot, admins, text, ticket_kb(tid))
    await notify(message.bot, staff_ids(("support",)) - admins, text)


@common.message(Command("tickets"))
async def cmd_tickets(message: types.Message):
    if rank_of(touch(message)) not in ADMIN_RANKS:
        return
    with db() as c:
        rows = c.execute("SELECT * FROM tickets WHERE status='open' ORDER BY id LIMIT 10").fetchall()
    if not rows:
        await message.answer("📭 Открытых заявок нет.")
    for t in rows:
        await message.answer(ticket_text(t), parse_mode="HTML", reply_markup=ticket_kb(t["id"]))


@common.message(Command("answer"))
async def cmd_answer(message: types.Message):
    if rank_of(touch(message)) not in ADMIN_RANKS:
        return
    parts = message.text.split(maxsplit=2)
    ticket = get_ticket(int(parts[1])) if len(parts) == 3 and parts[1].isdecimal() else None
    if not ticket:
        await message.answer("Формат: /answer номер текст")
        return
    try:
        await message.bot.send_message(
            ticket["user_id"], f"🎧 Ответ по заявке №{ticket['id']}:\n\n{parts[2][:1500]}")
    except Exception:
        await message.answer("Не удалось доставить ответ.")
        return
    close_ticket(ticket["id"], "done")
    await message.answer("✅ Ответ отправлен, заявка закрыта.")


@common.callback_query(F.data.startswith("tk:"))
async def on_ticket(call: types.CallbackQuery):
    if rank_of(touch(call)) not in ADMIN_RANKS:
        await call.answer("Нет прав", show_alert=True)
        return
    _, action, tid = call.data.split(":")
    if not close_ticket(int(tid), "done" if action == "done" else "rejected"):
        await call.answer("Заявка уже закрыта", show_alert=True)
        return
    await call.answer("Готово")
    result = "решена ✅" if action == "done" else "отклонена ❌"
    await notify(call.bot, [get_ticket(int(tid))["user_id"]], f"🎧 Заявка №{tid} {result}")
    if call.message:
        await call.message.edit_reply_markup(reply_markup=None)
        await call.message.answer(f"Заявка №{tid} {result}")


# ---------------- ЗАПРОС НА ОПЛАТУ ----------------
LAST_BUY = {}  # (user_id, режим) -> время последнего запроса


@common.callback_query(F.data.in_({"buy:pro", "buy:master"}))
async def on_buy(call: types.CallbackQuery):
    uid = touch(call)
    mode = call.data.split(":")[1]
    if time.time() - LAST_BUY.get((uid, mode), 0) < 600:
        await call.answer("Запрос уже отправлен, дождитесь ответа.", show_alert=True)
        return
    user = get_user(uid)
    name = f"@{call.from_user.username}" if call.from_user.username else "—"
    text = (f"💳 <b>Запрос на оплату: {MODE_NAMES[mode]}</b>\n"
            f"От: {html.escape(user['nick'] or '—')} {html.escape(name)} (<code>{uid}</code>)\n"
            f"После оплаты: <code>/give {html.escape(name)} {mode} 30</code>")
    sent = 0
    for chat_id in staff_ids(("creator", "support")):
        try:
            await call.bot.send_message(chat_id, text, parse_mode="HTML")
            sent += 1
        except Exception:
            log.warning("не смог отправить запрос на оплату %s", chat_id)
    if sent:
        LAST_BUY[(uid, mode)] = time.time()
    await call.answer("✅ Запрос отправлен, с вами свяжутся." if sent
                      else "Не удалось отправить, напишите в ЛС.", show_alert=True)


# ---------------- УПРАВЛЕНИЕ (только создатель) ----------------
@common.message(Command("assistant_off", "assistant_on"))
async def cmd_assistant(message: types.Message):
    if message.from_user.id != DAO_ID:
        return
    off = args_of(message)[0].split("@")[0].lower() == "/assistant_off"
    set_setting("assistant", "off" if off else "on")
    await message.answer("⏸ Ассистент выключен." if off else "▶️ Ассистент включён.")


@common.message(Command("remodel"))
async def cmd_remodel(message: types.Message):
    if message.from_user.id != DAO_ID:
        return
    args = args_of(message)
    match = re.fullmatch(r"glyph-(free|pro|master)(-[\d.]+)?", args[1].lower()) if len(args) == 3 else None
    if not match:
        await message.answer("Формат: /remodel Glyph-master-0.1 модель\n"
                             "Режимы: Glyph-free, Glyph-pro, Glyph-master. Модели: /aimodels")
        return
    mode, target = match[1], args[2]
    try:
        names = await list_models()
    except Exception:
        log.exception("models failed")
        await message.answer("Не смог проверить список моделей в Klinch, попробуйте позже.")
        return
    found = next((n for n in names if n.lower() == target.lower()), None)
    if not found:
        await message.answer("Такой модели в Klinch нет. Список: /aimodels")
        return
    MODELS[mode] = found
    set_setting(f"model:{mode}", found)
    await message.answer(f"✅ {args[1]} → {found}")


# ---------------- КНОПКИ МЕНЮ ----------------
@common.callback_query(F.data.in_({"menu", "modes", "limit", "help", "shop", "promo", "support", "tab"})
                       | F.data.startswith("set:"))
async def on_button(call: types.CallbackQuery):
    uid = touch(call)
    data = call.data
    if data.startswith("set:"):
        mode = data[4:]
        if mode not in ORDER or ORDER[mode] > ORDER[access_level(uid)]:
            await call.answer("🔒 Режим нужно купить: кнопка «Магазин»", show_alert=True)
            return
        set_mode(uid, mode)
        data = "modes"
    if data == "tab":
        if rank_of(uid) not in STAFF_RANKS:
            await call.answer("Нет прав", show_alert=True)
            return
        await call.answer()
        if call.message:
            await send_long(call.message, tab_text(), kb(BACK))
        return
    await call.answer()
    screens = {
        "menu": lambda: (menu_text(), main_menu(uid)),
        "modes": lambda: (modes_text(), modes_kb(uid)),
        "limit": lambda: (limit_text(uid), kb(BACK)),
        "help": lambda: (help_text(uid), kb(BACK)),
        "shop": lambda: (shop_text(), shop_kb()),
        "promo": lambda: (PROMO_HINT, kb(BACK)),
        "support": lambda: (SUPPORT_HINT, kb(BACK)),
    }
    text, markup = screens[data]()
    if call.message:
        try:
            await call.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
        except TelegramBadRequest:
            pass  # текст не изменился или сообщение слишком старое


# ---------------- ОБЯЗАТЕЛЬНАЯ РЕГИСТРАЦИЯ ----------------
async def require_registration(handler, event, data):
    user = event.from_user
    if not user or user.is_bot or user.id == DAO_ID:
        return await handler(event, data)

    # /start пропускаем всегда, иначе зарегистрироваться будет нельзя
    if isinstance(event, types.Message) and re.match(r"^/start(?![A-Za-z0-9_])", event.text or ""):
        return await handler(event, data)

    row = get_user(user.id)
    if row and row["registered"]:
        return await handler(event, data)

    example = f"/start Ник @{user.username or 'юз'}"
    if isinstance(event, types.CallbackQuery):
        await event.answer(f"🔒 Сначала зарегистрируйся: {example}", show_alert=True)
    else:
        await event.answer(f"🔒 Сначала зарегистрируйся:\n<code>{html.escape(example)}</code>",
                           parse_mode="HTML")


dp.message.outer_middleware(require_registration)
dp.callback_query.outer_middleware(require_registration)


ai = GlyphAI()
dp.include_router(common)
dp.include_router(ai.router)


async def main():
    init_db()
    await setup_models()
    bot = Bot(BOT_TOKEN)
    await bot.delete_webhook()
    await bot.set_my_commands([types.BotCommand(command=c, description=d) for c, d in (
        ("start", "Регистрация"), ("menu", "Меню"), ("help", "Помощь"), ("modes", "Режимы"),
        ("limit", "Мой лимит"), ("set", "Сменить режим"), ("shop", "Магазин"),
        ("promo", "Промокод"), ("support", "Поддержка"))])
    if "ТВОЙ" in AI_API_KEY:
        log.error("AI_API_KEY не задан в переменных окружения")
    log.info("Glyph started")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())

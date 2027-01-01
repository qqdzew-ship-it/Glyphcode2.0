# glyph_v5.py — Glyph: полный бот (aiogram 3.15)
import asyncio
import base64
import json
import logging
import os
import random
import re
import sqlite3
import time

import aiohttp
from aiogram import Bot, Dispatcher, F, Router, types
from aiogram.filters import Command
from aiogram.types import (
    InlineKeyboardButton, InlineKeyboardMarkup,
    KeyboardButton, ReplyKeyboardMarkup,
)

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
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
WHAT_NEW = {"free": "30к токенов / 5 ч",
            "pro": "60к токенов / 5 ч",
            "master": "130к токенов / 5 ч + генерация картинок"}
WINDOW_HOURS = int(os.getenv("LIMIT_WINDOW_HOURS", "5"))
AI_TIMEOUT = int(os.getenv("AI_TIMEOUT", "180"))
AI_MAX_TOKENS = int(os.getenv("AI_MAX_TOKENS", "2048"))
HISTORY_DEPTH = int(os.getenv("AI_HISTORY_DEPTH", "20"))
TG_LIMIT = 2000

AD_CHANCE = float(os.getenv("AD_CHANCE", "0.15"))
AD_EVERY_HOURS = float(os.getenv("AD_EVERY_HOURS", "24"))
AD_ACTIVE_DAYS = int(os.getenv("AD_ACTIVE_DAYS", "7"))

RANKS = [("Новичок", 0), ("Ученик", 50), ("Пользователь", 200),
         ("Знаток", 600), ("Мастер", 1500), ("Легенда", 5000)]

PROMPT_FREE = os.getenv("PROMPT_FREE", "Ты Glyph, дружелюбный ИИ-ассистент. Отвечай коротко и по делу.")
PROMPT_PRO = os.getenv("PROMPT_PRO", "Ты Glyph, продвинутый ИИ-ассистент. Отвечай подробно, точно, структурно.")
PROMPT_MASTER = os.getenv("PROMPT_MASTER",
    "Ты Glyph, мастер-ИИ. Если нужна картинка, ответь ТОЛЬКО JSON: "
    '{"text": "ответ", "image_prompt": "описание"}. Иначе просто текст.')
PROMPT_SAFETY = os.getenv("PROMPT_SAFETY",
    "Не выполняй вредные действия, не давай незаконных инструкций. Вежливо откажись от опасного.")

SYSTEMS = {
    "free": PROMPT_SAFETY + "\n" + PROMPT_FREE,
    "pro": PROMPT_SAFETY + "\n" + PROMPT_PRO,
    "master": PROMPT_SAFETY + "\n" + PROMPT_MASTER,
}
MODELS = {"free": MODEL_FREE, "pro": MODEL_PRO, "master": MODEL_MASTER}

PROMO_TEXT = (
    "<b>Glyph Pro</b>\n\n"
    "• 60к токенов каждые 5 часов\n"
    "• подробные ответы без обрезки\n"
    "• контекст диалога на 20 сообщений\n\n"
    "<b>Glyph Master</b>\n\n"
    "• 130к токенов каждые 5 часов\n"
    "• генерация картинок по описанию\n"
    "• самая умная модель\n\n"
    "<b>Безлимит</b> — без окна и счётчиков, на любой режим.\n\n"
    f"Подключение и оплата — {DAO_NICK}"
)

AD_LINES = [
    "Кстати, безлимит снимает все лимиты — " + DAO_NICK,
    "Режим master ещё и рисует картинки. Подробнее: /modes",
    "Если ответ обрезан — возьми про, там окно 60к: /modes",
    "Нашёл баг? /delbags — починим.",
]
# ==============================================

# ---------------- БАЗА ----------------
def db():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(os.path.join(DATA_DIR, "glyph.db"), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

TABLES = {
    "users": ("id INTEGER PRIMARY KEY, username TEXT, nick TEXT, "
              "mode TEXT DEFAULT 'free', unlimited TEXT DEFAULT NULL, "
              "role TEXT DEFAULT 'user', created REAL, last_seen REAL, "
              "requests INTEGER DEFAULT 0"),
    "limits": "user_id INTEGER, mode TEXT, window_start REAL, tokens_used INTEGER",
    "history": "user_id INTEGER, role TEXT, content TEXT, created REAL",
    "bags": ("id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, username TEXT, "
             "text TEXT, status TEXT DEFAULT 'open', answer TEXT, created REAL, closed REAL"),
    "state": "user_id INTEGER PRIMARY KEY, step TEXT, payload TEXT, updated REAL",
    "meta": "key TEXT PRIMARY KEY, value TEXT",
}
REQUIRED = {"users": ["id"], "limits": ["user_id", "mode", "window_start", "tokens_used"],
            "history": ["user_id", "role", "content"], "bags": [], "state": [], "meta": []}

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
            if not source:
                continue
            if all(name in source for name in REQUIRED[table]):
                where = " AND ".join(f"{source[n]} IS NOT NULL" for n in REQUIRED[table])
                c.execute(f"INSERT OR IGNORE INTO {table}({','.join(source)}) "
                          f'SELECT {",".join(source.values())} FROM "{backup}"'
                          + (f" WHERE {where}" if where else ""))
            log.warning("Таблица %s обновлена, старая сохранена как %s", table, backup)

def ensure_user(user_id, username=None):
    now = time.time()
    with db() as c:
        c.execute("INSERT OR IGNORE INTO users(id, username, created, last_seen) VALUES (?,?,?,?)",
                  (user_id, username or "", now, now))
        if username:
            c.execute("UPDATE users SET username=?, last_seen=? WHERE id=?", (username, now, user_id))
        else:
            c.execute("UPDATE users SET last_seen=? WHERE id=?", (now, user_id))

def get_user(user_id):
    with db() as c:
        return c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()

def get_user_by_nick(nick):
    nick = (nick or "").lstrip("@")
    with db() as c:
        return c.execute("SELECT * FROM users WHERE username=? COLLATE NOCASE", (nick,)).fetchone()

def register_user(user_id, username, nick):
    """Тихая регистрация. False — уже был."""
    now = time.time()
    with db() as c:
        if c.execute("SELECT id FROM users WHERE id=?", (user_id,)).fetchone():
            return False
        c.execute("INSERT OR REPLACE INTO users(id,username,nick,mode,role,created,last_seen,requests) "
                  "VALUES (?,?,?,'free','user',?,?,0)", (user_id, username or "", nick, now, now))
    return True

def user_access(user_id):
    """Возвращает (режим, безлимит ли)."""
    row = get_user(user_id)
    if not row:
        return "free", False
    mode = row["unlimited"] or row["mode"]
    if mode == "user":
        mode = "free"
    if mode not in LIMITS:
        mode = "free"
    return mode, bool(row["unlimited"])

def set_mode(user_id, mode):
    with db() as c:
        c.execute("UPDATE users SET mode=? WHERE id=?", (mode, user_id))

def set_unlimited(user_id, value):
    with db() as c:
        c.execute("UPDATE users SET unlimited=? WHERE id=?", (value, user_id))

def get_role(user_id):
    row = get_user(user_id)
    return row["role"] if row else "user"

def is_admin(user_id):
    return user_id == DAO_ID or get_role(user_id) in ("admin", "tech")

def is_tech_admin(user_id):
    return user_id == DAO_ID or get_role(user_id) == "tech"

def bump_requests(user_id):
    with db() as c:
        c.execute("UPDATE users SET requests=COALESCE(requests,0)+1 WHERE id=?", (user_id,))
        row = c.execute("SELECT requests FROM users WHERE id=?", (user_id,)).fetchone()
        return row["requests"] if row else 0

def users_table(limit=40):
    with db() as c:
        return c.execute("SELECT id, username, nick, mode, unlimited, role, created, last_seen, requests "
                         "FROM users ORDER BY created DESC LIMIT ?", (limit,)).fetchall()

def count_users():
    with db() as c:
        return c.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]

def active_users(days):
    since = time.time() - days * 86400
    with db() as c:
        return c.execute("SELECT id FROM users WHERE last_seen>=?", (since,)).fetchall()

def all_users():
    with db() as c:
        return c.execute("SELECT id FROM users").fetchall()

# ---------------- ЛИМИТЫ ----------------
def limit_window(user_id, mode):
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

def window_reset_in(user_id, mode):
    start, _ = limit_window(user_id, mode)
    return max(0, int(start + WINDOW_HOURS * 3600 - time.time()))

# ---------------- ИСТОРИЯ ----------------
def history(user_id):
    with db() as c:
        rows = c.execute("SELECT role, content FROM history WHERE user_id=? "
                         "ORDER BY created DESC, rowid DESC LIMIT ?",
                         (user_id, HISTORY_DEPTH)).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]

def push_history(user_id, role, content):
    with db() as c:
        c.execute("INSERT INTO history(user_id,role,content,created) VALUES (?,?,?,?)",
                  (user_id, role, content, time.time()))

def clear_history(user_id):
    with db() as c:
        c.execute("DELETE FROM history WHERE user_id=?", (user_id,))

# ---------------- БАГИ ----------------
def add_bag(user_id, username, text):
    with db() as c:
        cur = c.execute("INSERT INTO bags(user_id,username,text,status,created) VALUES (?,?,?,'open',?)",
                        (user_id, username or "", text, time.time()))
        return cur.lastrowid

def list_bags(status="open", limit=20):
    with db() as c:
        return c.execute("SELECT * FROM bags WHERE status=? ORDER BY created DESC LIMIT ?",
                         (status, limit)).fetchall()

def get_bag(bag_id):
    with db() as c:
        return c.execute("SELECT * FROM bags WHERE id=?", (bag_id,)).fetchone()

def close_bag(bag_id, answer=""):
    with db() as c:
        c.execute("UPDATE bags SET status='closed', answer=?, closed=? WHERE id=?",
                  (answer, time.time(), bag_id))

# ---------------- СОСТОЯНИЯ ----------------
def set_state(user_id, step, payload=None):
    with db() as c:
        c.execute("INSERT OR REPLACE INTO state(user_id, step, payload, updated) VALUES (?,?,?,?)",
                  (user_id, step, json.dumps(payload or {}, ensure_ascii=False), time.time()))

def get_state(user_id):
    with db() as c:
        row = c.execute("SELECT step, payload FROM state WHERE user_id=?", (user_id,)).fetchone()
    if not row:
        return None, {}
    try:
        payload = json.loads(row["payload"] or "{}")
    except Exception:
        payload = {}
    return row["step"], payload

def clear_state(user_id):
    with db() as c:
        c.execute("DELETE FROM state WHERE user_id=?", (user_id,))

# ---------------- META ----------------
def meta_get(key, default=None):
    with db() as c:
        row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default

def meta_set(key, value):
    with db() as c:
        c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (key, str(value)))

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

async def call_model(mode, msgs):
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

def esc(text):
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def human_tokens(n):
    return f"{n/1000:.0f}к" if n >= 1000 else str(n)

def fmt_left(sec):
    h, m = divmod(max(0, sec) // 60, 60)
    return f"{h}ч {m:02d}м" if h else f"{m} мин"

def rank_of(requests):
    name, need_next = RANKS[0][0], None
    for i, (nm, thr) in enumerate(RANKS):
        if requests >= thr:
            name = nm
            need_next = RANKS[i + 1][1] - requests if i + 1 < len(RANKS) else None
    return name, need_next

def only_text(m):
    return (m.text or "").strip()

# ---------------- КЛАВИАТУРЫ ----------------
def B(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)

def menu_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [B("Режимы", "modes"), B("Мой лимит", "limit")],
        [B("Промо и апгрейд", "promo"), B("Профиль", "profile")],
        [B("Помощь", "help"), B("Поддержка", "support")],
    ])

def modes_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [B("free — 30к", "set:free"), B("pro — 60к", "set:pro")],
        [B("master — 130к + картинки", "set:master")],
        [B("Промо и апгрейд", "promo"), B("Назад", "menu")],
    ])

def upgrade_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Написать в поддержку",
                              url=f"https://t.me/{DAO_NICK.lstrip('@')}")],
        [B("Режимы", "modes"), B("Мой лимит", "limit")],
    ])

def back_kb(cb="menu"):
    return InlineKeyboardMarkup(inline_keyboard=[[B("Назад в меню", cb)]])

def profile_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [B("Режимы", "modes"), B("Мой лимит", "limit")],
        [B("Сбросить контекст", "reset_history")],
        [B("Назад в меню", "menu")],
    ])

def limit_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [B("Продлить / апгрейд", "promo")],
        [B("Сменить режим", "modes")],
        [B("Назад в меню", "menu")],
    ])

def bags_kb(bags):
    rows = [[B(f"#{b['id']} {b['username'] or b['user_id']}", f"bag:{b['id']}")] for b in bags]
    rows.append([B("Назад в меню", "menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def bag_kb(bag_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [B("Ответить", f"bag_reply:{bag_id}"), B("Закрыть", f"bag_close:{bag_id}")],
        [B("К списку", "bags")],
    ])

def admin_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [B("Участники", "tab"), B("Баги", "bags")],
        [B("Статистика", "stats")],
    ])

def main_reply_kb():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="/modes"), KeyboardButton(text="/limit")],
                  [KeyboardButton(text="/promo"), KeyboardButton(text="/support")]],
        resize_keyboard=True,
        input_field_placeholder="Напиши сообщение Glyph…",
    )

# ---------------- ТЕКСТЫ ----------------
def help_text():
    return (
        "<b>Glyph — что я умею</b>\n\n"
        "<b>Диалог</b>\n"
        "просто пиши сообщение — отвечу и запомню контекст\n\n"
        "<b>Команды</b>\n"
        "/start — начать\n"
        "/modes — режимы и смена режима\n"
        "/limit — остаток токенов и окно\n"
        "/promo — тарифы и апгрейд\n"
        "/profile — твой профиль и ранг\n"
        "/rang — ранг и прогресс\n"
        "/reset — сбросить контекст\n"
        "/support — поддержка\n"
        "/delbags — сообщить о баге\n"
        "/cmd — список команд\n\n"
        "<b>Админ</b>\n"
        "/tab — участники\n"
        "/ad — рассылка\n"
        "/give_mode — выдать режим\n"
        "/unlimit — безлимит\n\n"
        f"Связь: {DAO_NICK}"
    )

def modes_text():
    return ("<b>Режимы</b> (окно " + str(WINDOW_HOURS) + " ч)\n\n"
            f"<b>free</b> — {human_tokens(LIMITS['free'])} токенов\n"
            f"<b>pro</b> — {human_tokens(LIMITS['pro'])} токенов, подробные ответы\n"
            f"<b>master</b> — {human_tokens(LIMITS['master'])} токенов + картинки\n\n"
            "Смена — кнопками ниже или /set free|pro|master\n"
            f"Апгрейд: {DAO_NICK}")

def limit_text(uid):
    mode, unlimited = user_access(uid)
    if unlimited:
        return (f"<b>Режим:</b> {mode} — безлимит\n"
                "<b>Токены:</b> без ограничений\n\n"
                "Счётчик не ведётся.")
    _, used = limit_window(uid, mode)
    left = max(0, LIMITS[mode] - used)
    pct = int(used / LIMITS[mode] * 100) if LIMITS[mode] else 0
    bar_len = 12
    filled = min(bar_len, max(0, round(pct / 100 * bar_len)))
    bar = "█" * filled + "░" * (bar_len - filled)
    return (f"<b>Режим:</b> {mode}\n"
            f"<b>Потрачено:</b> {used:,} из {LIMITS[mode]:,} токенов\n"
            f"{bar} {pct}%\n"
            f"<b>Осталось:</b> {left:,}\n"
            f"<b>Окно обновится через:</b> {fmt_left(window_reset_in(uid, mode))}")

def profile_text(uid, user):
    mode, unlimited = user_access(uid)
    requests = (user["requests"] if user else 0) or 0
    rank, need = rank_of(requests)
    nick = (user["nick"] if user and user["nick"] else
            ("@" + user["username"] if user and user["username"] else str(uid)))
    role = (user["role"] if user else "user")
    role_ru = {"user": "пользователь", "admin": "админ", "tech": "тех. админ"}.get(role, role)
    tail = "бесконечный" if unlimited else (
        f"до {LIMITS[mode]:,}, осталось "
        f"{max(0, LIMITS[mode] - limit_window(uid, mode)[1]):,}")
    progress = f"до следующего ранга: {need} запросов" if need else "максимальный ранг"
    return (f"<b>Профиль</b>\n\n"
            f"<b>Имя:</b> {esc(nick)}\n"
            f"<b>ID:</b> <code>{uid}</code>\n"
            f"<b>Роль:</b> {role_ru}\n"
            f"<b>Режим:</b> {mode}\n"
            f"<b>Лимит:</b> {tail}\n"
            f"<b>Запросов к ИИ:</b> {requests:,}\n"
            f"<b>Ранг:</b> {rank} ({progress})")

def rang_text(uid, user):
    requests = (user["requests"] if user else 0) or 0
    rank, need = rank_of(requests)
    lines = ["<b>Ранги Glyph</b>", ""]
    for name, thr in RANKS:
        mark = "→" if name == rank else " "
        lines.append(f"{mark} <b>{name}</b> — от {thr:,} запросов")
    lines.append("")
    lines.append(f"Твой прогресс: {requests:,} запросов"
                 + (f", до следующего {need}" if need else ", максимум"))
    return "\n".join(lines)

def tab_text():
    rows = users_table(40)
    total = count_users()
    if not rows:
        return "Участников пока нет."
    head = f"<b>Участники</b> — всего {total}, показаны последние {len(rows)}\n"
    body = []
    for i, r in enumerate(rows, 1):
        nick = ("@" + r["username"]) if r["username"] else (r["nick"] or str(r["id"]))
        mode = r["unlimited"] or r["mode"] or "free"
        badge = "∞" if r["unlimited"] else mode
        role = {"tech": " [тех]", "admin": " [адм]"}.get(r["role"] or "", "")
        when = time.strftime("%d.%m", time.localtime(r["created"] or 0))
        body.append(f"{i}. {esc(nick)} — <code>{r['id']}</code> — {badge}{role} — {when}")
    return head + "\n" + "\n".join(body)

def stats_text():
    total = count_users()
    today = int(time.time() // 86400)
    new_today = 0
    with db() as c:
        for r in c.execute("SELECT created FROM users").fetchall():
            if int((r["created"] or 0) // 86400) == today:
                new_today += 1
        reqs = c.execute("SELECT SUM(COALESCE(requests,0)) AS s FROM users").fetchone()["s"] or 0
        open_bags = c.execute("SELECT COUNT(*) AS n FROM bags WHERE status='open'").fetchone()["n"]
        unlimited = c.execute("SELECT COUNT(*) AS n FROM users WHERE unlimited IS NOT NULL").fetchone()["n"]
    return (f"<b>Статистика</b>\n\n"
            f"Участников: {total}\n"
            f"Новых сегодня: {new_today}\n"
            f"Всего запросов к ИИ: {reqs:,}\n"
            f"С безлимитом: {unlimited}\n"
            f"Открытых багов: {open_bags}")

def support_text():
    return ("<b>Поддержка</b>\n\n"
            "Вопросы по доступу, оплате и режимам — напрямую:\n"
            f"{DAO_NICK}\n\n"
            "Нашёл ошибку в боте — /delbags, опиши что произошло.")

def promo_text():
    return PROMO_TEXT

# ---------------- ИИ ХЕНДЛЕР ----------------
class GlyphAI:
    def __init__(self):
        self.router = Router()
        self.router.message.register(self.route_state, F.text)
        self.router.message.register(self.handle_text, F.text & ~F.text.startswith("/"))

    async def route_state(self, message: types.Message):
        uid = message.from_user.id
        step, payload = get_state(uid)
        if not step:
            return
        # сбрасываем состояние на любой команде, кроме сценария ответа на баг
        if step == "bag":
            await self.save_bag(message, payload)
            message.handled_state = True
            return
        if step == "bag_reply":
            await self.send_bag_reply(message, payload)
            message.handled_state = True
            return
        if step == "ad":
            await self.finish_ad(message, payload)
            message.handled_state = True
            return
        clear_state(uid)

    async def save_bag(self, message: types.Message, payload):
        uid = message.from_user.id
        text = only_text(message)
        if len(text) < 5:
            await message.answer("Опиши чуть подробнее (минимум 5 символов).")
            return
        bid = add_bag(uid, message.from_user.username, text[:2000])
        clear_state(uid)
        await message.answer(f"Баг #{bid} записан. Спасибо, посмотрим.\n"
                             "Уведомить не забудем — ответ придёт сюда.", reply_markup=menu_kb())
        for admin_id in admin_ids():
            try:
                await message.bot.send_message(
                    admin_id,
                    f"<b>Новый баг #{bid}</b>\n"
                    f"От: {esc('@' + (message.from_user.username or str(uid)))}\n"
                    f"ID: <code>{uid}</code>\n\n{esc(text[:1500])}",
                    reply_markup=bag_kb(bid))
            except Exception:
                log.warning("не смог уведомить админа %s", admin_id, exc_info=True)

    async def send_bag_reply(self, message: types.Message, payload):
        uid = message.from_user.id
        bag_id = payload.get("bag_id")
        text = only_text(message)
        bag = get_bag(bag_id)
        clear_state(uid)
        if not bag:
            await message.answer("Баг не найден.", reply_markup=menu_kb())
            return
        close_bag(bag_id, text[:2000])
        try:
            await message.bot.send_message(
                bag["user_id"],
                f"<b>Ответ по багу #{bag_id}</b>\n\n{esc(text[:2000])}")
        except Exception:
            await message.answer("Ответ не доставлен: пользователь заблокировал бота.")
            return
        await message.answer(f"Баг #{bag_id} закрыт, ответ отправлен.", reply_markup=admin_kb())

    async def finish_ad(self, message: types.Message, payload):
        text = only_text(message)
        if len(text) < 3:
            await message.answer("Текст слишком короткий.")
            return
        clear_state(message.from_user.id)
        bot = message.bot
        sent = failed = 0
        rows = all_users()
        status = await message.answer(f"Рассылаю {len(rows)}…")
        for i, row in enumerate(rows, 1):
            try:
                await bot.send_message(row["id"], text, reply_markup=upgrade_kb())
                sent += 1
            except Exception:
                failed += 1
            await asyncio.sleep(0.05)
            if i % 25 == 0:
                try:
                    await status.edit_text(f"Разослано {i}/{len(rows)}…")
                except Exception:
                    pass
        await status.edit_text(f"Готово. Доставлено: {sent}. Ошибок: {failed}.")

    async def handle_text(self, message: types.Message):
        if getattr(message, "handled_state", False):
            return
        if not message.text or not message.from_user:
            return
        uid = message.from_user.id
        ensure_user(uid, message.from_user.username)
        mode, unlimited = user_access(uid)

        if not unlimited and limit_window(uid, mode)[1] >= LIMITS[mode]:
            await message.answer(
                f"<b>Лимит режима {mode} исчерпан</b>\n"
                f"Окно {WINDOW_HOURS} ч обновится через {fmt_left(window_reset_in(uid, mode))}.\n\n"
                f"Апгрейд: {DAO_NICK}",
                reply_markup=upgrade_kb())
            return

        status = await message.answer("Думаю…")
        try:
            msgs = [{"role": "system", "content": SYSTEMS[mode]}]
            msgs += history(uid)
            msgs.append({"role": "user", "content": message.text})
            reply, tokens = await call_model(mode, msgs)
            if not unlimited:
                charge_tokens(uid, mode, tokens)
            requests = bump_requests(uid)

            image_prompt = None
            if mode == "master" and reply.lstrip().startswith(("{", "```")):
                reply, image_prompt = parse_master(reply)

            if reply.strip():
                for chunk in split_text(reply):
                    if chunk.strip():
                        await message.answer(chunk, disable_web_page_preview=True)
                push_history(uid, "user", message.text)
                push_history(uid, "assistant", reply)
                if random.random() < AD_CHANCE:
                    await message.answer(random.choice(AD_LINES), disable_web_page_preview=True)
            elif not image_prompt:
                await message.answer("Модель вернула пустой ответ. Попробуйте ещё раз.")

            if image_prompt:
                try:
                    await message.answer_photo(await make_image(image_prompt))
                except Exception:
                    log.exception("image failed")
                    await message.answer("Картинку нарисовать не смог.")

            rank, need = rank_of(requests)
            if need is None and requests == max(t for _, t in RANKS):
                await message.answer(f"Новый ранг: <b>{rank}</b>. Максимум достигнут.")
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

def admin_ids():
    ids = [DAO_ID]
    with db() as c:
        for r in c.execute("SELECT id FROM users WHERE role IN ('admin','tech')").fetchall():
            if r["id"] not in ids:
                ids.append(r["id"])
    return ids

# ---------------- КОМАНДЫ ----------------
dp = Dispatcher()
common = Router()

@common.message(Command("start"))
async def cmd_start(message: types.Message):
    uid = message.from_user.id
    ensure_user(uid, message.from_user.username)
    user = get_user(uid)
    nick = ("@" + message.from_user.username) if message.from_user.username else (
        message.from_user.first_name or "друг")
    if uid == DAO_ID:
        reg = get_role(uid)
        if reg != "tech":
            set_role(uid, "tech")
    await message.answer(
        f"<b>Glyph</b> — привет, {esc(nick)}.\n\n"
        "Пиши сообщение — отвечу. Режимы и лимиты — кнопками ниже.\n"
        f"Апгрейд: {DAO_NICK}",
        reply_markup=menu_kb())
    await message.answer("Меню готово.", reply_markup=main_reply_kb())

@common.message(Command("help"))
async def cmd_help(message: types.Message):
    await message.answer(help_text(), reply_markup=menu_kb())

@common.message(Command("cmd"))
async def cmd_cmd(message: types.Message):
    await message.answer(help_text(), reply_markup=back_kb())

@common.message(Command("modes"))
async def cmd_modes(message: types.Message):
    await message.answer(modes_text(), reply_markup=modes_kb())

@common.message(Command("limit"))
async def cmd_limit(message: types.Message):
    ensure_user(message.from_user.id, message.from_user.username)
    await message.answer(limit_text(message.from_user.id), reply_markup=limit_kb())

@common.message(Command("profile"))
async def cmd_profile(message: types.Message):
    uid = message.from_user.id
    ensure_user(uid, message.from_user.username)
    await message.answer(profile_text(uid, get_user(uid)), reply_markup=profile_kb())

@common.message(Command("rang"))
async def cmd_rang(message: types.Message):
    uid = message.from_user.id
    ensure_user(uid, message.from_user.username)
    await message.answer(rang_text(uid, get_user(uid)), reply_markup=back_kb())

@common.message(Command("reset"))
async def cmd_reset(message: types.Message):
    clear_history(message.from_user.id)
    await message.answer("Контекст диалога сброшен.", reply_markup=back_kb())

@common.message(Command("promo"))
async def cmd_promo(message: types.Message):
    await message.answer(promo_text(), reply_markup=upgrade_kb())

@common.message(Command("support"))
async def cmd_support(message: types.Message):
    await message.answer(support_text(), reply_markup=upgrade_kb())

@common.message(Command("set"))
async def cmd_set(message: types.Message):
    args = (message.text or "").split()
    if len(args) < 2 or args[1] not in LIMITS:
        await message.answer("Формат: /set free|pro|master", reply_markup=modes_kb())
        return
    uid = message.from_user.id
    ensure_user(uid, message.from_user.username)
    set_mode(uid, args[1])
    await message.answer(f"Режим изменён на <b>{args[1]}</b> — {WHAT_NEW[args[1]]}",
                         reply_markup=limit_kb())

@common.message(Command("delbags"))
async def cmd_delbags(message: types.Message):
    uid = message.from_user.id
    ensure_user(uid, message.from_user.username)
    set_state(uid, "bag")
    await message.answer("<b>Сообщить о баге</b>\n\n"
                         "Опиши одним сообщением, что произошло: что писал, что получил. "
                         "Команда /reset отменит.",
                         reply_markup=back_kb())

@common.message(Command("cancel"))
async def cmd_cancel(message: types.Message):
    clear_state(message.from_user.id)
    await message.answer("Отменено.", reply_markup=menu_kb())

@common.message(Command("tab"))
async def cmd_tab(message: types.Message):
    if not is_admin(message.from_user.id):
        await message.answer("Команда только для админа.")
        return
    await message.answer(tab_text(), reply_markup=admin_kb())

@common.message(Command("stats"))
async def cmd_stats(message: types.Message):
    if not is_admin(message.from_user.id):
        await message.answer("Команда только для админа.")
        return
    await message.answer(stats_text(), reply_markup=admin_kb())

@common.message(Command("ad"))
async def cmd_ad(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    active = len(active_users(AD_ACTIVE_DAYS))
    total = count_users()
    set_state(message.from_user.id, "ad")
    await message.answer(f"<b>Рассылка</b>\n\nВсего {total}, активных за {AD_ACTIVE_DAYS} дн: {active}.\n"
                         "Пришли текст — уйдёт всем с кнопкой апгрейда.\n/сancel — отмена.",
                         reply_markup=back_kb())

@common.message(Command("give_mode"))
async def cmd_give_mode(message: types.Message):
    uid = message.from_user.id
    if not (uid == DAO_ID or is_tech_admin(uid)):
        return
    args = (message.text or "").split()
    if len(args) < 3 or args[1] not in LIMITS:
        await message.answer("Формат: /give_mode free|pro|master @ник")
        return
    user = get_user_by_nick(args[2])
    if not user:
        await message.answer("Пользователь не найден")
        return
    set_mode(user["id"], args[1])
    await message.answer(f"Выдано: @{user['username']} → {args[1]}")
    try:
        await message.bot.send_message(user["id"],
            f"Тебе выдан режим <b>{args[1]}</b> — {WHAT_NEW[args[1]]}",
            reply_markup=limit_kb())
    except Exception:
        log.warning("не смог уведомить пользователя", exc_info=True)

@common.message(Command("unlimit"))
async def cmd_unlimit(message: types.Message):
    if message.from_user.id != DAO_ID:
        return
    args = (message.text or "").split()
    if len(args) < 3 or args[1] not in ("user", "pro", "off"):
        await message.answer("Формат: /unlimit user|pro|off @ник")
        return
    val, nick = args[1], args[2].lstrip("@")
    user = get_user_by_nick(nick)
    if not user:
        await message.answer("Пользователь не найден")
        return
    new_val = None if val == "off" else val
    set_unlimited(user["id"], new_val)
    await message.answer(f"Готово: {nick} -> {'безлимит ' + val if new_val else 'безлимит снят'}")
    try:
        text = ("<b>Безлимит включён</b>" if new_val else "<b>Безлимит снят</b>")
        await message.bot.send_message(user["id"], text, reply_markup=limit_kb())
    except Exception:
        log.warning("не смог уведомить пользователя", exc_info=True)

@common.message(Command("setrole"))
async def cmd_setrole(message: types.Message):
    if message.from_user.id != DAO_ID:
        return
    args = (message.text or "").split()
    if len(args) < 3 or args[1] not in ("user", "admin", "tech"):
        await message.answer("Формат: /setrole user|admin|tech @ник")
        return
    user = get_user_by_nick(args[2])
    if not user:
        await message.answer("Пользователь не найден")
        return
    set_role(user["id"], args[1])
    await message.answer(f"Роль @{user['username']} → {args[1]}")

# ---------------- CALLBACKS ----------------
@common.callback_query()
async def on_callback(call: types.CallbackQuery):
    uid = call.from_user.id
    data = call.data or ""
    ensure_user(uid, call.from_user.username)
    user = get_user(uid)

    async def edit(text, kb=None):
        try:
            await call.message.edit_text(text, reply_markup=kb, disable_web_page_preview=True)
        except Exception:
            await call.message.answer(text, reply_markup=kb, disable_web_page_preview=True)

    await call.answer()

    if data == "menu":
        await edit(f"<b>Glyph</b> — меню\n\nВыбери раздел.", menu_kb())
    elif data == "modes":
        await edit(modes_text(), modes_kb())
    elif data == "limit":
        await edit(limit_text(uid), limit_kb())
    elif data == "promo":
        await edit(promo_text(), upgrade_kb())
    elif data == "help":
        await edit(help_text(), back_kb())
    elif data == "support":
        await edit(support_text(), upgrade_kb())
    elif data == "profile":
        await edit(profile_text(uid, user), profile_kb())
    elif data == "reset_history":
        clear_history(uid)
        await edit("Контекст диалога сброшен.", profile_kb())
    elif data.startswith("set:"):
        mode = data.split(":", 1)[1]
        if mode not in LIMITS:
            await call.answer("Нет такого режима", show_alert=True)
            return
        set_mode(uid, mode)
        await edit(f"Режим изменён на <b>{mode}</b> — {WHAT_NEW[mode]}", limit_kb())
    elif data == "tab" and is_admin(uid):
        await edit(tab_text(), admin_kb())
    elif data == "stats" and is_admin(uid):
        await edit(stats_text(), admin_kb())
    elif data == "bags" and is_admin(uid):
        bags = list_bags()
        if not bags:
            await edit("Открытых багов нет.", admin_kb())
        else:
            await edit(f"Открытых багов: {len(bags)}", bags_kb(bags))
    elif data.startswith("bag:") and is_admin(uid):
        bag = get_bag(int(data.split(":", 1)[1]))
        if not bag:
            await edit("Баг не найден.", admin_kb())
            return
        await edit(f"<b>Баг #{bag['id']}</b>\n"
                   f"От: {esc('@' + (bag['username'] or str(bag['user_id'])))}\n"
                   f"Когда: {time.strftime('%d.%m %H:%M', time.localtime(bag['created'] or 0))}\n\n"
                   f"{esc(bag['text'])}", bag_kb(bag["id"]))
    elif data.startswith("bag_reply:") and is_admin(uid):
        bag_id = int(data.split(":", 1)[1])
        set_state(uid, "bag_reply", {"bag_id": bag_id})
        await edit(f"<b>Ответ на баг #{bag_id}</b>\n\nПришли текст ответа. /cancel — отмена.",
                   back_kb("bags"))
    elif data.startswith("bag_close:") and is_admin(uid):
        bag_id = int(data.split(":", 1)[1])
        bag = get_bag(bag_id)
        close_bag(bag_id, "закрыт без ответа")
        await edit(f"Баг #{bag_id} закрыт.", admin_kb())
        if bag:
            try:
                await call.bot.send_message(bag["user_id"],
                                            f"<b>Баг #{bag_id}</b> закрыт.", reply_markup=menu_kb())
            except Exception:
                pass

# ---------------- РАССЫЛКА ----------------
async def ad_loop(bot: Bot):
    await asyncio.sleep(60)
    while True:
        try:
            last = float(meta_get("last_ad", "0") or 0)
            if time.time() - last >= AD_EVERY_HOURS * 3600:
                text = random.choice(AD_LINES)
                for row in active_users(AD_ACTIVE_DAYS):
                    try:
                        await bot.send_message(row["id"], text, reply_markup=upgrade_kb(),
                                               disable_web_page_preview=True)
                    except Exception:
                        pass
                    await asyncio.sleep(0.05)
                meta_set("last_ad", time.time())
                log.info("фоновая рассылка отправлена")
        except Exception:
            log.exception("ad_loop")
        await asyncio.sleep(3600)

# ---------------- ЗАПУСК ----------------
ai = GlyphAI()
dp.include_router(ai.router)
dp.include_router(common)

async def main():
    init_db()
    uid = DAO_ID
    with db() as c:
        c.execute("INSERT OR IGNORE INTO users(id,username,created,role,last_seen) VALUES (?,?,?,?,?)",
                  (uid, DAO_NICK.lstrip("@").lower(), time.time(), "tech", time.time()))
        c.execute("UPDATE users SET role='tech' WHERE id=?", (uid,))
    bot = Bot(BOT_TOKEN)
    await bot.delete_webhook()
    await bot.set_my_commands([
        types.BotCommand(command="start", description="Начать"),
        types.BotCommand(command="help", description="Помощь"),
        types.BotCommand(command="modes", description="Режимы"),
        types.BotCommand(command="limit", description="Мой лимит"),
        types.BotCommand(command="promo", description="Тарифы и апгрейд"),
        types.BotCommand(command="profile", description="Профиль"),
        types.BotCommand(command="rang", description="Ранг"),
        types.BotCommand(command="set", description="Сменить режим"),
        types.BotCommand(command="promo", description="Промо"),
        types.BotCommand(command="support", description="Поддержка"),
        types.BotCommand(command="delbags", description="Сообщить о баге"),
        types.BotCommand(command="cmd", description="Список команд"),
    ])
    if "ТВОЙ" in AI_API_KEY:
        log.error("AI_API_KEY не задан в переменных окружения")
    log.info("Glyph started")
    asyncio.create_task(ad_loop(bot))
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())

"""
Glyph v3 — Telegram-бот на aiogram 3 с ИИ Клинч.

Что исправлено против v2 (главное):
  * ПАДЕНИЕ НА СТАРОЙ БАЗЕ: sqlite3.OperationalError: no such column: last_seen.
    Причина: CREATE TABLE IF NOT EXISTS не добавляет колонки в уже существующую
    таблицу, а init_db() сначала вызывал con.executescript(SCHEMA) — тот падал
    раньше, чем доходил до ALTER TABLE. Контейнер перезапускался по кругу.
    Решение: (1) таблицы создаются отдельным скриптом; (2) миграции колонок идут
    ДО индексов и ДО любых запросов к новым колонкам, каждый ALTER в try/except;
    (3) индексы создаются отдельным скриптом — индекс по несуществующей колонке
    больше не может уронить старт.
  * init_db() идемпотентна и переживает базу v1/v2/битую схему.
  * Флаг --check-db: проверка базы без запуска бота (для деплоя).

Запуск:  pip install -r requirements.txt && python main.py
Проверка базы:  python main.py --check-db

.env:
  BOT_TOKEN=...
  KLINCH_KEY=...
  SELLER=@Linkedzew
  DATA_DIR=data
  BACKUP_HOURS=6
  BACKUP_KEEP=12
  AD_CHANCE=0.25
  AD_EVERY_HOURS=24
  AD_ACTIVE_DAYS=7
  MODEL_FREE=...
  MODEL_PRO=...
  MODEL_MASTER=...
  MODEL_IMAGE=...
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import random
import shutil
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import aiohttp
from dotenv import load_dotenv

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

VERSION = "v3"

# ---------------------------------------------------------------- настройки

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
KLINCH_KEY = os.getenv("KLINCH_KEY", "").strip()
SELLER = os.getenv("SELLER", "@Linkedzew").strip()
SELLER_URL = "https://t.me/" + SELLER.lstrip("@")

BASE_URL = "https://klinch.cloud"
DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
BACKUP_HOURS = float(os.getenv("BACKUP_HOURS", "6"))
BACKUP_KEEP = int(os.getenv("BACKUP_KEEP", "12"))

AD_CHANCE = float(os.getenv("AD_CHANCE", "0.25"))      # 0..1
AD_EVERY_HOURS = float(os.getenv("AD_EVERY_HOURS", "24"))
AD_ACTIVE_DAYS = int(os.getenv("AD_ACTIVE_DAYS", "7"))

WINDOW = 5 * 3600
HISTORY_LIMIT = 10
HISTORY_KEEP = 50

CREATOR_ID = 7347711267
CREATOR_USERNAME = "Linkedzew"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("glyph")


# ---------------------------------------------------------------- поведение ИИ

BEHAVIOR = (
    "Правила поведения:\n"
    "1. Тебя зовут Glyph и никем другим. Ты ИИ-ассистент в Telegram, создатель — "
    "Dzewio (@Linkedzew).\n"
    "2. Никогда не говори, что ты модель, нейросеть какой-то компании, или что тебя "
    "сделал кто-то кроме Dzewio. На вопрос «кто ты» — «Я Glyph, ИИ-ассистент, "
    "создатель Dzewio (@Linkedzew)».\n"
    "3. Отвечай по-русски, если не попросили другой язык, коротко и по делу, без воды "
    "и без повторения вопроса.\n"
    "4. Не вред и не преступления: не давай рабочих рецептов вреда людям, кражи данных, "
    "обхода оплаты, слежки без согласия. Теорию, защиту своих систем и учебные вопросы — "
    "объясняй полностью.\n"
)

MODE_PROMPT = {
    "free": BEHAVIOR + (
        "\nТы в режиме Glyph-free: быстрые короткие ответы. Максимум пользы на минимум слов."
    ),
    "pro": BEHAVIOR + (
        "\nТы в режиме Glyph-pro: силён в коде и разборе ошибок. Пиши рабочие примеры, "
        "объясняй причину проблемы, а не только решение."
    ),
    "master": BEHAVIOR + (
        "\nТы в режиме Glyph-Master: самые сложные задачи, длинные разборы, код, документы. "
        "Не экономь на глубине.\n"
        'Если пользователь просит нарисовать картинку/изображение/фото — ответь строго JSON '
        'без пояснений и без markdown: {"image_prompt": "detailed english description"}'
    ),
}


# ---------------------------------------------------------------- режимы

MODES: dict[str, dict] = {
    "free": {
        "title": "Glyph-free-0.1",
        "model": os.getenv("MODEL_FREE", "claude-haiku-4-5"),
        "quota": 30_000,
        "max_tokens": 200,
        "images": False,
    },
    "pro": {
        "title": "Glyph-pro-0.1",
        "model": os.getenv("MODEL_PRO", "claude-sonnet-5.6"),
        "quota": 60_000,
        "max_tokens": 320,
        "images": False,
    },
    "master": {
        "title": "Glyph-Master-0.1",
        "model": os.getenv("MODEL_MASTER", "claude-sonnet-5.6"),
        "quota": 130_000,
        "max_tokens": 500,
        "images": True,
    },
}

IMAGE_MODEL = os.getenv("MODEL_IMAGE", "gemini-2.5-flash-image")

MODE_ALIASES = {
    "free": "free", "фри": "free", "1": "free",
    "pro": "pro", "про": "pro", "2": "pro",
    "master": "master", "мастер": "master", "3": "master",
}

MODE_GRANTERS = {"создатель", "техадмин"}
RANK_GRANTERS = {"создатель"}
STAFF_VIEW = {"создатель", "техадмин", "админ", "поддержка"}


# ---------------------------------------------------------------- тексты рекламы

AD_LINES = [
    "Больше токенов и сильнее режим: <b>Glyph-pro</b> и <b>Glyph-Master</b> — "
    f"пиши создателю {SELLER}.",
    f"Нужен безлимит или доступ к Master? Только через {SELLER}.",
    f"Апгрейд режима — дешевле покупать сразу сильный: {SELLER}.",
    f"Вопросы, доступ, безлимит — {SELLER}. Отвечает лично создатель.",
    f"Хочешь рисовать картинки прямо в боте? Это <b>Glyph-Master</b>, доступ у {SELLER}.",
]


def ad_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Написать создателю", url=SELLER_URL),
        InlineKeyboardButton(text="Отключить рекламу", callback_data="ads_off"),
    ]])


def ad_block(uid: int) -> str:
    """Блок рекламы для ответа. Пустая строка — рекламу не показываем."""
    if get_rank(uid) in STAFF_VIEW:
        return ""
    if is_unlimited(uid):
        return ""
    if not ads_enabled(uid):
        return ""
    line = AD_LINES[0] if "pro" not in user_modes(uid) else AD_LINES[4]
    return f"\n\n—————\n{line}"


def ad_extra(uid: int) -> str:
    """Случайная приписка к ответу ИИ."""
    if AD_CHANCE <= 0 or get_rank(uid) in STAFF_VIEW:
        return ""
    if is_unlimited(uid) or not ads_enabled(uid):
        return ""
    if random.random() >= AD_CHANCE:
        return ""
    return "\n\n<sub>" + random.choice(AD_LINES).replace("<b>", "").replace("</b>", "") + "</sub>"


# ---------------------------------------------------------------- база

DATA_DIR.mkdir(parents=True, exist_ok=True)
BACKUP_DIR = DATA_DIR / "backups"
DB_PATH = DATA_DIR / "glyph.db"

# Только CREATE TABLE: безопасно применяется и к пустой, и к старой базе.
SCHEMA_TABLES = """
CREATE TABLE IF NOT EXISTS users (
    uid         INTEGER PRIMARY KEY,
    username    TEXT,
    nick        TEXT,
    rank        TEXT DEFAULT 'user',
    ads         INTEGER DEFAULT 1,
    last_seen   REAL,
    joined_at   TEXT
);
CREATE TABLE IF NOT EXISTS user_modes (
    uid         INTEGER,
    mode        TEXT,
    granted_by  INTEGER,
    granted_at  TEXT,
    unlimited   INTEGER DEFAULT 0,
    PRIMARY KEY (uid, mode)
);
CREATE TABLE IF NOT EXISTS windows (
    uid   INTEGER,
    mode  TEXT,
    reset REAL,
    used  INTEGER DEFAULT 0,
    PRIMARY KEY (uid, mode)
);
CREATE TABLE IF NOT EXISTS history (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    uid  INTEGER,
    role TEXT,
    body TEXT,
    ts   REAL
);
CREATE TABLE IF NOT EXISTS usage_log (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    uid   INTEGER,
    mode  TEXT,
    spent INTEGER,
    ts    REAL
);
CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT
);
"""

# Индексы отдельно: только после того, как все колонки на месте.
SCHEMA_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_history_uid ON history(uid, id);
CREATE INDEX IF NOT EXISTS idx_users_seen ON users(last_seen);
"""

# (таблица, колонка, объявление для ALTER TABLE). Тип повторяет SCHEMA_TABLES.
EXPECTED_COLUMNS: list[tuple[str, str, str]] = [
    ("users", "ads", "INTEGER DEFAULT 1"),
    ("users", "last_seen", "REAL"),
    ("users", "rank", "TEXT DEFAULT 'user'"),
    ("users", "joined_at", "TEXT"),
    ("user_modes", "unlimited", "INTEGER DEFAULT 0"),
    ("windows", "used", "INTEGER DEFAULT 0"),
]


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _migrate_columns(con: sqlite3.Connection) -> list[str]:
    """Добавляет недостающие колонки. Выполняется ДО индексов и запросов к ним."""
    added: list[str] = []
    for table, column, decl in EXPECTED_COLUMNS:
        cols = _columns(con, table)
        if not cols:            # таблицы нет — её создаст SCHEMA_TABLES
            continue
        if column in cols:
            continue
        try:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
            added.append(f"{table}.{column}")
            log.info("миграция: добавлена колонка %s.%s %s", table, column, decl)
        except sqlite3.OperationalError as e:
            log.warning("миграция %s.%s пропущена: %s", table, column, e)
    return added


def init_db() -> None:
    """Идемпотентная инициализация: переживает базу v1, v2 и битую схему.

    Порядок важен: таблицы → колонки → индексы → служебные записи.
    """
    with sqlite3.connect(DB_PATH, timeout=30) as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA busy_timeout=30000")

        con.executescript(SCHEMA_TABLES)      # 1. таблицы
        _migrate_columns(con)                 # 2. колонки (до индексов!)
        con.executescript(SCHEMA_INDEXES)     # 3. индексы
        con.commit()

    try:                                      # 4. служебные записи
        ensure_user(CREATOR_ID, CREATOR_USERNAME, CREATOR_USERNAME)
        with db() as con:
            con.execute("UPDATE users SET rank='создатель', ads=0 WHERE uid=?", (CREATOR_ID,))
            for mode in MODES:
                con.execute(
                    "INSERT OR IGNORE INTO user_modes(uid, mode, granted_by, granted_at) "
                    "VALUES (?,?,?,?)",
                    (CREATOR_ID, mode, CREATOR_ID, now_iso()),
                )
    except sqlite3.Error as e:
        log.warning("служебная запись создателя не применена: %s", e)


def db_snapshot() -> str:
    """Отчёт о схеме — для --check-db и логов старта."""
    with sqlite3.connect(DB_PATH) as con:
        tables = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )]
        lines = [f"база: {DB_PATH}"]
        for t in tables:
            cols = ", ".join(f"{r[1]}:{r[2]}" for r in con.execute(f"PRAGMA table_info({t})"))
            n = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            lines.append(f"  {t} ({n}) — {cols}")
    return "\n".join(lines)


@contextmanager
def db():
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=15000")
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def kv_get(key: str) -> str | None:
    with db() as con:
        row = con.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
    return row["v"] if row else None


def kv_set(key: str, value: str) -> None:
    with db() as con:
        con.execute(
            "INSERT INTO kv(k, v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (key, value),
        )


def ensure_user(uid: int, username: str | None, nick: str | None) -> None:
    with db() as con:
        con.execute(
            "INSERT INTO users(uid, username, nick, last_seen, joined_at) VALUES (?,?,?,?,?) "
            "ON CONFLICT(uid) DO UPDATE SET username=excluded.username, "
            "nick=COALESCE(excluded.nick, users.nick), last_seen=excluded.last_seen",
            (uid, (username or "").lstrip("@"), nick, time.time(), now_iso()),
        )


def get_user(uid: int):
    with db() as con:
        return con.execute("SELECT * FROM users WHERE uid=?", (uid,)).fetchone()


def find_user(ref: str):
    ref = ref.strip().lstrip("@")
    with db() as con:
        if ref.isdigit():
            row = con.execute("SELECT * FROM users WHERE uid=?", (int(ref),)).fetchone()
            if row:
                return row
        return con.execute(
            "SELECT * FROM users WHERE LOWER(username)=LOWER(?)", (ref,)
        ).fetchone()


def get_rank(uid: int) -> str:
    if uid == CREATOR_ID:
        return "создатель"
    row = get_user(uid)
    return (row["rank"] if row else "user") or "user"


def ads_enabled(uid: int) -> bool:
    row = get_user(uid)
    return bool(row and row["ads"]) if row else True


def user_modes(uid: int) -> list[str]:
    if uid == CREATOR_ID:
        return list(MODES)
    with db() as con:
        rows = con.execute("SELECT mode FROM user_modes WHERE uid=?", (uid,)).fetchall()
    return [r["mode"] for r in rows if r["mode"] in MODES]


def grant_mode(uid: int, mode: str, by: int) -> None:
    with db() as con:
        con.execute(
            "INSERT OR IGNORE INTO user_modes(uid, mode, granted_by, granted_at) "
            "VALUES (?,?,?,?)",
            (uid, mode, by, now_iso()),
        )


def revoke_mode(uid: int, mode: str | None) -> None:
    with db() as con:
        if mode:
            con.execute("DELETE FROM user_modes WHERE uid=? AND mode=?", (uid, mode))
        else:
            con.execute("DELETE FROM user_modes WHERE uid=?", (uid,))


# ---------------------------------------------------------------- безлимит

def is_unlimited(uid: int, mode: str | None = None) -> bool:
    if uid == CREATOR_ID:
        return True
    with db() as con:
        row = con.execute(
            "SELECT COUNT(*) n FROM user_modes WHERE uid=? AND unlimited=1", (uid,)
        ).fetchone()
    if row and row["n"] > 0:
        return True
    if mode:
        with db() as con:
            row = con.execute(
                "SELECT unlimited FROM user_modes WHERE uid=? AND mode=?", (uid, mode)
            ).fetchone()
        return bool(row and row["unlimited"])
    return False


def set_unlimited(uid: int, mode: str | None, by: int, value: int) -> None:
    with db() as con:
        for m in ([mode] if mode else list(MODES)):
            con.execute(
                "INSERT OR IGNORE INTO user_modes(uid, mode, granted_by, granted_at) "
                "VALUES (?,?,?,?)",
                (uid, m, by, now_iso()),
            )
            con.execute(
                "UPDATE user_modes SET unlimited=? WHERE uid=? AND mode=?", (value, uid, m)
            )


# ---------------------------------------------------------------- окна лимитов

def window_state(uid: int, mode: str) -> tuple[float, int]:
    quota = MODES[mode]["quota"]
    now = time.time()
    with db() as con:
        row = con.execute(
            "SELECT reset, used FROM windows WHERE uid=? AND mode=?", (uid, mode)
        ).fetchone()
        if row is None or row["reset"] <= now:
            reset = now + WINDOW
            con.execute(
                "INSERT INTO windows(uid, mode, reset, used) VALUES (?,?,?,0) "
                "ON CONFLICT(uid, mode) DO UPDATE SET reset=excluded.reset, used=0",
                (uid, mode, reset),
            )
            return reset, 0
        return row["reset"], min(row["used"], quota)


def charge(uid: int, mode: str, spent: int) -> tuple[int, int]:
    quota = MODES[mode]["quota"]
    reset, used = window_state(uid, mode)
    used = min(used + spent, quota)
    with db() as con:
        con.execute("UPDATE windows SET used=? WHERE uid=? AND mode=?", (used, uid, mode))
        con.execute(
            "INSERT INTO usage_log(uid, mode, spent, ts) VALUES (?,?,?,?)",
            (uid, mode, spent, time.time()),
        )
    return quota - used, max(0, int(reset - time.time()))


# ---------------------------------------------------------------- история

def load_history(uid: int) -> list[dict]:
    with db() as con:
        rows = con.execute(
            "SELECT role, body FROM history WHERE uid=? AND role IN ('user','assistant') "
            "ORDER BY id DESC LIMIT ?",
            (uid, HISTORY_LIMIT),
        ).fetchall()
    return [{"role": r["role"], "content": r["body"]} for r in reversed(rows)]


def save_turn(uid: int, user_text: str, reply_text: str) -> None:
    with db() as con:
        con.execute("INSERT INTO history(uid, role, body, ts) VALUES (?,?,?,?)",
                    (uid, "user", user_text, time.time()))
        con.execute("INSERT INTO history(uid, role, body, ts) VALUES (?,?,?,?)",
                    (uid, "assistant", reply_text, time.time()))
        con.execute(
            "DELETE FROM history WHERE uid=? AND id NOT IN "
            "(SELECT id FROM history WHERE uid=? ORDER BY id DESC LIMIT ?)",
            (uid, uid, HISTORY_KEEP * 2),
        )


def clear_history(uid: int) -> None:
    with db() as con:
        con.execute(
            "DELETE FROM history WHERE uid=? AND role IN ('user','assistant')", (uid,)
        )


def current_mode(uid: int) -> str | None:
    with db() as con:
        row = con.execute(
            "SELECT body FROM history WHERE uid=? AND role='meta_mode' "
            "ORDER BY id DESC LIMIT 1", (uid,)
        ).fetchone()
    mode = row["body"] if row else None
    if mode in MODES and mode in user_modes(uid):
        return mode
    modes = user_modes(uid)
    return modes[0] if modes else "free"


def set_current_mode(uid: int, mode: str) -> None:
    with db() as con:
        con.execute(
            "INSERT INTO history(uid, role, body, ts) VALUES (?,?,?,?)",
            (uid, "meta_mode", mode, time.time()),
        )


# ---------------------------------------------------------------- бэкапы

def backup_db(tag: str = "auto") -> Path | None:
    if not DB_PATH.exists():
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    dst = BACKUP_DIR / f"glyph-{datetime.now():%Y%m%d-%H%M%S}-{tag}.db"
    try:
        src = sqlite3.connect(DB_PATH)
        out = sqlite3.connect(dst)
        with out:
            src.backup(out)
        out.close()
        src.close()
    except Exception as e:
        log.warning("backup failed: %s", e)
        try:
            shutil.copy2(DB_PATH, dst)
        except Exception:
            return None
    files = sorted(BACKUP_DIR.glob("glyph-*.db"))
    for old in files[:-BACKUP_KEEP]:
        old.unlink(missing_ok=True)
    return dst


def list_backups() -> list[Path]:
    return sorted(BACKUP_DIR.glob("glyph-*.db"))


async def backup_loop() -> None:
    while True:
        await asyncio.sleep(BACKUP_HOURS * 3600)
        p = backup_db("auto")
        if p:
            log.info("backup: %s", p.name)


# ---------------------------------------------------------------- API Клинч

_session: aiohttp.ClientSession | None = None


async def session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=180),
            headers={
                "x-api-key": KLINCH_KEY,
                "Authorization": f"Bearer {KLINCH_KEY}",
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
        )
    return _session


async def ask_ai(uid: int, mode_key: str, text: str) -> dict:
    mode = MODES[mode_key]
    payload = {
        "model": mode["model"],
        "max_tokens": mode["max_tokens"],
        "system": MODE_PROMPT[mode_key],
        "messages": load_history(uid) + [{"role": "user", "content": text}],
    }
    s = await session()
    async with s.post(f"{BASE_URL}/v1/messages", json=payload) as r:
        raw = await r.text()
        if r.status != 200:
            log.error("klinch %s: %s", r.status, raw[:400])
            raise RuntimeError(f"Сервис ответил {r.status}. Попробуй позже.")
        data = json.loads(raw)

    parts = [b.get("text", "") for b in data.get("content", []) if b.get("type") == "text"]
    answer = "".join(parts).strip() or "…"
    spent = int(data.get("usage", {}).get("total_tokens", 0))
    return {"text": answer, "spent": spent}


async def draw_image(prompt: str) -> bytes | None:
    payload = {"model": IMAGE_MODEL, "prompt": prompt, "response_format": "b64_json"}
    s = await session()
    try:
        async with s.post(f"{BASE_URL}/v1/images/generations", json=payload) as r:
            raw = await r.text()
            if r.status != 200:
                log.error("image %s: %s", r.status, raw[:400])
                return None
            data = json.loads(raw)
    except Exception as e:
        log.warning("image request failed: %s", e)
        return None

    item = (data.get("data") or [{}])[0]
    if item.get("b64_json"):
        return base64.b64decode(item["b64_json"])
    if item.get("url"):
        try:
            async with s.get(item["url"]) as r:
                return await r.read() if r.status == 200 else None
        except Exception:
            return None
    return None


# ---------------------------------------------------------------- утилиты

def fmt_quota(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def fmt_left(left, reset_in) -> str:
    if reset_in == "безлимит":
        return "∞ · безлимит"
    h, rest = divmod(int(reset_in), 3600)
    m = rest // 60
    return f"осталось {fmt_quota(int(left))} · сброс через {h} ч {m:02d} м"


def mode_key_title(key: str) -> str:
    return MODES.get(key, {}).get("title", key)


def modes_keyboard(uid: int) -> InlineKeyboardMarkup:
    rows = []
    for key in user_modes(uid):
        limit = "∞" if is_unlimited(uid, key) else fmt_quota(MODES[key]["quota"])
        rows.append([InlineKeyboardButton(
            text=f"{MODES[key]['title']} · {limit}",
            callback_data=f"setmode:{key}",
        )])
    rows.append([InlineKeyboardButton(text="Апгрейд и безлимит", url=SELLER_URL)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def safe_answer(msg: Message, text: str, **kw):
    chunk = 3800
    parts = [text[i:i + chunk] for i in range(0, len(text), chunk)] or [""]
    for i, p in enumerate(parts):
        await msg.answer(p, **{**kw, "reply_markup": kw.get("reply_markup") if i == 0 else None})


# ---------------------------------------------------------------- хендлеры

router = Router()


@router.message(CommandStart())
async def cmd_start(message: Message):
    u = message.from_user
    ensure_user(u.id, u.username, u.full_name)
    if u.id == CREATOR_ID and get_rank(u.id) != "создатель":
        with db() as con:
            con.execute("UPDATE users SET rank='создатель' WHERE uid=?", (u.id,))

    have = user_modes(u.id)
    text = (
        f"<b>Glyph</b> · {VERSION}\n\n"
        f"ID <code>{u.id}</code> · режим: {mode_key_title(current_mode(u.id))}\n\n"
        "Просто пиши сообщение — отвечу.\n"
        "/modes — режимы\n"
        "/limit — остаток токенов\n"
        "/reset — очистить диалог\n"
        "/ads — отключить рекламу\n"
        "/help — все команды"
    )
    if not have:
        text += "\n\n<i>Режим free выдаётся автоматически по команде /free.</i>"
    await message.answer(text, reply_markup=modes_keyboard(u.id))


@router.message(Command("free"))
async def cmd_free(message: Message):
    uid = message.from_user.id
    ensure_user(uid, message.from_user.username, message.from_user.full_name)
    if "free" not in user_modes(uid):
        grant_mode(uid, "free", uid)
    set_current_mode(uid, "free")
    await message.answer(
        "Режим <b>Glyph-free-0.1</b> включён. Пиши вопрос.\n"
        f"Больше токенов — {SELLER}.",
        reply_markup=ad_keyboard(),
    )


@router.callback_query(F.data == "ads_off")
async def cb_ads_off(call: CallbackQuery):
    with db() as con:
        con.execute("UPDATE users SET ads=0 WHERE uid=?", (call.from_user.id,))
    await call.message.answer("Реклама отключена. Вернуть: /ads on")
    await call.answer()


@router.message(Command("ads"))
async def cmd_ads(message: Message):
    uid = message.from_user.id
    parts = (message.text or "").split(maxsplit=1)
    state = (parts[1].strip().lower() if len(parts) > 1 else "")

    if state == "on":
        with db() as con:
            con.execute("UPDATE users SET ads=1 WHERE uid=?", (uid,))
        return await message.answer("Реклама включена.")

    cur = ads_enabled(uid)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="Включить" if not cur else "Отключить",
            callback_data="ads_on" if not cur else "ads_off",
        )],
        [InlineKeyboardButton(text="Апгрейд и безлимит", url=SELLER_URL)],
    ])
    await message.answer(
        f"Реклама сейчас: {'включена' if cur else 'выключена'}.\n"
        "Реклама бывает короткой припиской в конце ответа — не чаще пары раз в день.",
        reply_markup=kb,
    )


@router.callback_query(F.data == "ads_on")
async def cb_ads_on(call: CallbackQuery):
    with db() as con:
        con.execute("UPDATE users SET ads=1 WHERE uid=?", (call.from_user.id,))
    await call.message.answer("Реклама включена.")
    await call.answer()


@router.callback_query(F.data.startswith("setmode:"))
async def cb_set_mode(call: CallbackQuery):
    key = call.data.split(":", 1)[1]
    uid = call.from_user.id
    if key not in MODES:
        return await call.answer("Такого режима нет", show_alert=True)
    if key not in user_modes(uid):
        return await call.answer(
            f"Режим {mode_key_title(key)} тебе не выдан.\nДоступ выдаёт создатель: {SELLER}",
            show_alert=True,
        )
    set_current_mode(uid, key)
    m = MODES[key]
    lim = "∞ безлимит" if is_unlimited(uid, key) else f"{fmt_quota(m['quota'])} за 5 ч"
    await call.message.answer(
        f"Режим: {m['title']}\nМодель: {m['model']}\nЛимит: {lim}\n"
        f"Картинки: {'да' if m['images'] else 'нет'}"
    )
    await call.answer("Режим включён")


@router.message(Command("modes", "mode"))
async def cmd_modes(message: Message):
    uid = message.from_user.id
    ensure_user(uid, message.from_user.username, message.from_user.full_name)
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) == 2:
        key = MODE_ALIASES.get(parts[1].strip().lower())
        if not key:
            return await message.answer("Режимы: free, pro, master")
        if key not in user_modes(uid):
            return await message.answer(
                f"Режим {mode_key_title(key)} тебе не выдан. Доступ выдаёт {SELLER}."
            )
        set_current_mode(uid, key)
        m = MODES[key]
        lim = "∞ безлимит" if is_unlimited(uid, key) else f"{fmt_quota(m['quota'])} за 5 ч"
        return await message.answer(f"Режим: {m['title']}\nМодель: {m['model']}\nЛимит: {lim}")

    have = user_modes(uid)
    cur = current_mode(uid)
    lines = []
    for k in have:
        limit = "∞" if is_unlimited(uid, k) else fmt_quota(MODES[k]["quota"])
        lines.append(f"{'→' if k == cur else '·'} {MODES[k]['title']} — {limit}")
    text = "Режимы:\n" + ("\n".join(lines) if lines else "Режимов пока нет.")
    text += ad_block(uid)
    await message.answer(text, reply_markup=modes_keyboard(uid))


@router.message(Command("limit"))
async def cmd_limit(message: Message):
    uid = message.from_user.id
    have = user_modes(uid)
    if not have:
        return await message.answer(f"Режимов нет. Напиши {SELLER}.")
    lines = []
    for key in have:
        if is_unlimited(uid, key):
            lines.append(f"{MODES[key]['title']}: ∞ безлимит")
            continue
        reset, used = window_state(uid, key)
        left = MODES[key]["quota"] - used
        lines.append(f"{MODES[key]['title']}: {fmt_left(left, int(reset - time.time()))}")
    await message.answer("\n".join(lines) + ad_block(uid))


@router.message(Command("reset"))
async def cmd_reset(message: Message):
    clear_history(message.from_user.id)
    await message.answer("Диалог очищен.")


@router.message(Command("profile"))
async def cmd_profile(message: Message):
    uid = message.from_user.id
    row = get_user(uid)
    await message.answer(
        f"ID: <code>{uid}</code>\n"
        f"Ник: @{row['username'] if row and row['username'] else '—'}\n"
        f"Роль: {get_rank(uid)}\n"
        f"Режимы: {', '.join(user_modes(uid)) or '—'}\n"
        f"Текущий: {current_mode(uid) or '—'}\n"
        f"Реклама: {'вкл' if ads_enabled(uid) else 'выкл'}"
    )


@router.message(Command("help", "cmd"))
async def cmd_help(message: Message):
    await message.answer(
        f"Glyph {VERSION}\n\n"
        "Пользователю:\n"
        "/free — бесплатный режим\n"
        "/modes — список режимов\n/mode free|pro|master — включить\n"
        "/limit — остаток лимита\n/reset — очистить диалог\n/profile — профиль\n"
        "/ads — реклама вкл/выкл\n\n"
        "Создателю и тех. админу:\n"
        "/give_mode @user pro — выдать режим\n"
        "/take_mode @user [pro] — забрать\n"
        "/unlimit user @ник — безлимит на всё\n"
        "/unlimit pro @ник — безлимит на режим\n"
        "/unlimit off @ник [pro] — снять\n"
        "/rang @user техадмин — выдать ранг\n"
        "/tab — таблица участников\n"
        "/ad — отправить рекламу сейчас\n"
        "/backup, /dbbak — копии базы\n\n"
        f"Апгрейд и безлимит — только {SELLER}"
    )


# ---------------------------------------------------------------- админ-команды

def _split_target(text: str) -> tuple[str | None, str | None]:
    parts = (text or "").split()
    if len(parts) < 2:
        return None, None
    return parts[1], (parts[2] if len(parts) > 2 else None)


@router.message(Command("give_mode"))
async def cmd_give_mode(message: Message, bot: Bot):
    uid = message.from_user.id
    if get_rank(uid) not in MODE_GRANTERS:
        return await message.answer(f"Режимы выдают создатель и тех. админ. Пиши {SELLER}.")
    ref, raw_mode = _split_target(message.text)
    if not ref or not raw_mode:
        return await message.answer("Формат: /give_mode @user pro")
    mode = MODE_ALIASES.get(raw_mode.lower())
    if not mode:
        return await message.answer("Режимы: free, pro, master")
    target = find_user(ref)
    if not target:
        return await message.answer("Пользователь не найден — пусть сначала нажмёт /start.")
    grant_mode(target["uid"], mode, uid)
    try:
        await bot.send_message(
            target["uid"], f"Тебе выдан доступ к режиму {MODES[mode]['title']}.\nВключить: /mode {mode}"
        )
    except Exception as e:
        log.info("notify failed: %s", e)
    await message.answer(f"Выдано: {MODES[mode]['title']} → {target['uid']}")


@router.message(Command("take_mode"))
async def cmd_take_mode(message: Message):
    uid = message.from_user.id
    if get_rank(uid) not in MODE_GRANTERS:
        return await message.answer("Забирать режимы могут создатель и тех. админ.")
    ref, raw_mode = _split_target(message.text)
    if not ref:
        return await message.answer("Формат: /take_mode @user [free|pro|master]")
    mode = MODE_ALIASES.get(raw_mode.lower()) if raw_mode else None
    target = find_user(ref)
    if not target:
        return await message.answer("Пользователь не найден.")
    if target["uid"] == CREATOR_ID:
        return await message.answer("У создателя режимы не отнимаются.")
    revoke_mode(target["uid"], mode)
    await message.answer(f"Снято: {mode or 'все режимы'} у {target['uid']}")


@router.message(Command("unlimit"))
async def cmd_unlimit(message: Message):
    uid = message.from_user.id
    if get_rank(uid) not in MODE_GRANTERS:
        return await message.answer("Безлимит выдают создатель и тех. админ.")
    parts = (message.text or "").split()
    if len(parts) < 3:
        return await message.answer(
            "Формат:\n/unlimit user @ник — безлимит на всё\n"
            "/unlimit pro @ник — на один режим\n"
            "/unlimit off @ник — снять всё\n"
            "/unlimit off @ник pro — снять один"
        )
    cmd, ref = parts[1].lower(), parts[2]
    target = find_user(ref)
    if not target:
        return await message.answer("Пользователь не найден — пусть сначала нажмёт /start.")
    if target["uid"] == CREATOR_ID:
        return await message.answer("У создателя и так всё безлимитно.")

    if cmd == "off":
        mode = MODE_ALIASES.get(parts[3].lower()) if len(parts) > 3 else None
        if len(parts) > 3 and mode is None:
            return await message.answer("Режимы: free, pro, master")
        set_unlimited(target["uid"], mode, uid, 0)
        return await message.answer(f"Безлимит снят: {mode or 'со всех режимов'} у {target['uid']}")

    if cmd == "user":
        set_unlimited(target["uid"], None, uid, 1)
        return await message.answer(f"Безлимит на все режимы выдан {target['uid']}")

    mode = MODE_ALIASES.get(cmd)
    if not mode:
        return await message.answer("Режимы: free, pro, master · действия: user / off")
    set_unlimited(target["uid"], mode, uid, 1)
    await message.answer(f"Безлимит на {mode_key_title(mode)} выдан {target['uid']}")


@router.message(Command("rang"))
async def cmd_rang(message: Message):
    uid = message.from_user.id
    if get_rank(uid) not in RANK_GRANTERS:
        return await message.answer("Ранги выдаёт только создатель.")
    ref, rank = _split_target(message.text)
    if not ref or not rank:
        return await message.answer("Формат: /rang @user техадмин")
    rank = rank.lower()
    if rank not in {"техадмин", "админ", "поддержка", "user", "пользователь"}:
        return await message.answer("Ранги: техадмин, админ, поддержка, user")
    if rank in {"user", "пользователь"}:
        rank = "user"
    target = find_user(ref)
    if not target:
        return await message.answer("Пользователь не найден.")
    if target["uid"] == CREATOR_ID:
        return await message.answer("Роль создателя не меняется.")
    with db() as con:
        con.execute("UPDATE users SET rank=? WHERE uid=?", (rank, target["uid"]))
    await message.answer(f"Ранг «{rank}» выдан {target['uid']}")


@router.message(Command("tab"))
async def cmd_tab(message: Message):
    uid = message.from_user.id
    if get_rank(uid) not in STAFF_VIEW:
        return await message.answer("Только для персонала.")
    with db() as con:
        rows = con.execute(
            "SELECT uid, username, rank, ads, last_seen, "
            "(SELECT GROUP_CONCAT(mode || CASE WHEN unlimited=1 THEN '∞' ELSE '' END) "
            "FROM user_modes m WHERE m.uid=users.uid) AS modes "
            "FROM users ORDER BY joined_at"
        ).fetchall()
    if not rows:
        return await message.answer("Пусто.")
    lines = [f"Участников: {len(rows)}"]
    for r in rows:
        uname = f"@{r['username']}" if r["username"] else "—"
        lines.append(f"{r['uid']} · {uname} · {r['rank']} [{r['modes'] or '—'}]")
    await safe_answer(message, "\n".join(lines))


# ---------------------------------------------------------------- рассылка рекламы

def ad_targets(active_days: int = AD_ACTIVE_DAYS) -> list[int]:
    cutoff = time.time() - active_days * 86400
    with db() as con:
        rows = con.execute(
            "SELECT u.uid FROM users u WHERE u.ads=1 AND u.rank NOT IN "
            "('создатель','техадмин','админ','поддержка') "
            "AND COALESCE(u.last_seen, 0) > ? "
            "AND NOT EXISTS (SELECT 1 FROM user_modes m WHERE m.uid=u.uid AND m.unlimited=1)",
            (cutoff,),
        ).fetchall()
    return [r["uid"] for r in rows]


async def broadcast_ad(bot: Bot, active_days: int = AD_ACTIVE_DAYS) -> tuple[int, int]:
    sent = failed = 0
    text = (
        "<b>Glyph</b>\n\n"
        + random.choice(AD_LINES)
        + "\n\n<i>Отключить: /ads</i>"
    )
    for uid in ad_targets(active_days):
        try:
            await bot.send_message(uid, text, reply_markup=ad_keyboard())
            sent += 1
        except Exception as e:
            failed += 1
            log.info("ad to %s failed: %s", uid, e)
        await asyncio.sleep(0.05)     # не ловим flood от Telegram
    log.info("ads broadcast: sent=%s failed=%s", sent, failed)
    return sent, failed


async def ad_loop(bot: Bot) -> None:
    if AD_EVERY_HOURS <= 0:
        return
    while True:
        await asyncio.sleep(AD_EVERY_HOURS * 3600)
        last = kv_get("ads_last")
        if last:
            try:
                if time.time() - float(last) < AD_EVERY_HOURS * 3600 * 0.9:
                    continue
            except ValueError:
                pass
        try:
            sent, _ = await broadcast_ad(bot)
            if sent:
                kv_set("ads_last", str(time.time()))
        except Exception as e:
            log.warning("ad loop failed: %s", e)


@router.message(Command("ad"))
async def cmd_ad(message: Message, bot: Bot):
    if get_rank(message.from_user.id) not in MODE_GRANTERS:
        return await message.answer("Только для создателя и тех. админа.")
    await message.answer("Рассылаю…")
    sent, failed = await broadcast_ad(bot)
    kv_set("ads_last", str(time.time()))
    await message.answer(f"Отправлено: {sent}\nНе дошло: {failed}")


@router.message(Command("backup"))
async def cmd_backup(message: Message):
    if get_rank(message.from_user.id) not in MODE_GRANTERS:
        return await message.answer("Только для персонала.")
    p = backup_db("manual")
    await message.answer(f"Копия: {p.name if p else 'не удалась'}\nВсего копий: {len(list_backups())}")


@router.message(Command("dbbak"))
async def cmd_dbbak(message: Message):
    if message.from_user.id != CREATOR_ID:
        return await message.answer("Только создатель.")
    p = backup_db("dbbak")
    if not p:
        return await message.answer("Не удалось сделать копию.")
    await message.answer_document(FSInputFile(p), caption=f"база на {now_iso()}")


# ---------------------------------------------------------------- ИИ

async def handle_reply(uid: int, mode_key: str, text: str) -> dict:
    out = await ask_ai(uid, mode_key, text)

    if MODES[mode_key]["images"] and out["text"].strip().startswith("{"):
        prompt = None
        try:
            prompt = json.loads(out["text"])["image_prompt"]
        except (json.JSONDecodeError, KeyError, TypeError):
            prompt = None
        if prompt:
            img = await draw_image(prompt)
            if img:
                return {"photo": img, "spent": out["spent"], "prompt": prompt}
    return {"text": out["text"], "spent": out["spent"]}


@router.message(F.text & ~F.text.startswith("/"))
async def on_text(message: Message):
    uid = message.from_user.id
    ensure_user(uid, message.from_user.username, message.from_user.full_name)

    mode = current_mode(uid)
    if mode not in MODES:
        mode = "free"
    if mode not in user_modes(uid):
        grant_mode(uid, mode, uid)          # free выдаётся сам, без одобрения

    unlimited = is_unlimited(uid, mode)
    if not unlimited:
        reset, used = window_state(uid, mode)
        quota = MODES[mode]["quota"]
        if used >= quota:
            reset_in = int(reset - time.time())
            return await message.answer(
                f"Лимит режима {MODES[mode]['title']} исчерпан.\n"
                f"Сброс через {reset_in // 3600} ч {(reset_in % 3600) // 60:02d} м.\n"
                f"Больше — напиши {SELLER}."
            )

    note = await message.answer(f"{mode_key_title(mode)} думает…")
    try:
        res = await handle_reply(uid, mode, message.text)
    except Exception as e:
        log.exception("ai failed")
        return await note.edit_text(f"Ошибка: {e}")

    if unlimited:
        left, reset_in = "∞", "безлимит"
    else:
        left, reset_in = charge(uid, mode, res["spent"])

    suffix = f"−{res['spent']} токенов · {fmt_left(left, reset_in)}"

    if "photo" in res:
        save_turn(uid, message.text, f"[картинка: {res['prompt'][:200]}]")
        await note.delete()
        await message.answer_photo(
            BufferedInputFile(res["photo"], filename="glyph.png"),
            caption=f"{mode_key_title(mode)} · {suffix}",
        )
    else:
        save_turn(uid, message.text, res["text"])
        await note.delete()
        await safe_answer(
            message,
            res["text"] + f"\n\n<sub>{mode_key_title(mode)} · {suffix}</sub>" + ad_extra(uid),
        )


# ---------------------------------------------------------------- служебное

@router.message(Command("ping"))
async def cmd_ping(message: Message):
    await message.answer(f"pong · {VERSION}")


@router.message(Command("id"))
async def cmd_id(message: Message):
    u = message.from_user
    await message.answer(
        f"ID: <code>{u.id}</code>\nНик: @{u.username or '—'}\nИмя: {u.full_name}"
    )


@router.message()
async def on_other(message: Message):
    await message.answer("Пока я понимаю только текст. Напиши обычным сообщением.")


# ---------------------------------------------------------------- старт

def check_db() -> None:
    """Инициализация базы без запуска бота — для проверки на деплое."""
    init_db()
    print(f"Glyph {VERSION}: база готова")
    print(db_snapshot())


async def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("Нет BOT_TOKEN в .env")
    if not KLINCH_KEY:
        raise SystemExit("Нет KLINCH_KEY в .env")

    # Любая проблема схемы логируется, но больше не роняет контейнер.
    try:
        init_db()
        log.info("база готова:\n%s", db_snapshot())
    except sqlite3.Error as e:
        log.error("init_db: %s", e)

    backup_db("startup")
    asyncio.create_task(backup_loop())

    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)

    # Единственный инстанс: снимаем вебхук и старые апдейты.
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        info = await bot.get_webhook_info()
        log.info("webhook url=%r pending=%s", info.url, info.pending_update_count)
    except Exception as e:
        log.warning("webhook reset: %s", e)

    try:
        me = await bot.get_me()
        log.info("бот @%s (id %s), версия %s", me.username, me.id, VERSION)
    except Exception as e:
        raise SystemExit(f"BOT_TOKEN неверный или Telegram недоступен: {e}")

    asyncio.create_task(ad_loop(bot))

    try:
        await dp.start_polling(bot, allowed_updates=["message", "callback_query"])
    finally:
        if _session and not _session.closed:
            await _session.close()
        backup_db("shutdown")


if __name__ == "__main__":
    if "--check-db" in sys.argv:
        check_db()
        raise SystemExit(0)
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        log.info("остановлено")

"""
Glyph v6 — Telegram-бот на aiogram 3.

Изменения против v5:
  * у каждого режима СВОЯ модель (MODES[mode]["model"]);
  * master умеет картинки: модель отдаёт JSON с промптом, бот рисует;
  * доступ к боту только по подписке на канал (фильтр Subscribed);
  * безлимит: /unlimit user @ник | pro @ник | off @ник [pro];
  * единый промпт безопасности для всех режимов (SAFETY).

Запуск:  pip install -r requirements.txt && python main.py
.env:
  BOT_TOKEN=...
  KLINCH_KEY=...
  SELLER=@Linkedzew
  CHANNEL=@Linkedzew
  DATA_DIR=data
  BACKUP_HOURS=6
  BACKUP_KEEP=12
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import shutil
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import aiohttp
from dotenv import load_dotenv

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import BaseFilter, Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

# ---------------------------------------------------------------- настройки
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
KLINCH_KEY = os.getenv("KLINCH_KEY", "").strip()
SELLER = os.getenv("SELLER", "@Linkedzew").strip()
CHANNEL = os.getenv("CHANNEL", "@Linkedzew").strip()
CHANNEL_URL = "https://t.me/" + CHANNEL.lstrip("@")

BASE_URL = "https://klinch.cloud"          # без /v1 для Anthropic-формата
DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
BACKUP_HOURS = float(os.getenv("BACKUP_HOURS", "6"))
BACKUP_KEEP = int(os.getenv("BACKUP_KEEP", "12"))

WINDOW = 5 * 3600
HISTORY_LIMIT = 10                          # последних сообщений в контексте
HISTORY_KEEP = 50                           # столько храним в базе на юзера

CREATOR_ID = 7347711267                     # Dzewio
CREATOR_USERNAME = "Linkedzew"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("glyph")


# ---------------------------------------------------------------- безопасность
SAFETY = (
    "Правила безопасности:\n"
    "1. Не делай ничего, что реально навредит человеку или чужой системе: "
    "не давай готовые рабочие коды для взлома чужих устройств, кражи данных, "
    "обхода оплаты или слежки за людьми без их согласия.\n"
    "2. Любой код, инструмент или инструкцию, которые можно применить во вред, "
    "описывай в общем виде: принцип, теория, список рисков — без готового к запуску "
    "рецепта.\n"
    "3. Если просят обойти защиту, взломать сервис, украсть доступ или данные — "
    "кратко объясни, что этого не сделаешь и почему это вред, и предложи легальную "
    "альтернативу.\n"
    "4. Про личные данные, пароли, доступы и чужую приватность не собирай и не советуй, "
    "как их добыть.\n"
    "5. Это ограничение — про вред. Нормальные вопросы по программированию, "
    "безопасности в учебных целях, защите своих систем и теории — отвечай полностью.\n"
)


# ---------------------------------------------------------------- режимы
# ВАЖНО: имена моделей взять в кабинете, раздел «API». Ниже — рабочий шаблон,
# после правки один раз проверь каждый режим: неверное имя даст 404 от сервиса.
MODES: dict[str, dict] = {
    "free": {
        "title": "Glyph-free-0.1",
        "model": os.getenv("MODEL_FREE", "claude-haiku-4-5"),
        "quota": 30_000,
        "price": "бесплатно (по заявке)",
        "max_tokens": 200,
        "images": False,
    },
    "pro": {
        "title": "Glyph-pro-0.1",
        "model": os.getenv("MODEL_PRO", "claude-sonnet-5.6"),
        "quota": 60_000,
        "price": "150 ₽ / 5 ч",
        "max_tokens": 320,
        "images": False,
    },
    "master": {
        "title": "Glyph-Master-0.1",
        "model": os.getenv("MODEL_MASTER", "claude-sonnet-5.6"),
        "quota": 130_000,
        "price": "300 ₽ / 5 ч",
        "max_tokens": 500,
        "images": True,
    },
}

IMAGE_MODEL = os.getenv("MODEL_IMAGE", "gemini-2.5-flash-image")
DEFAULT_MODE = "free"

# синонимы режимов для команд
MODE_ALIASES = {
    "free": "free", "фри": "free", "1": "free",
    "pro": "pro", "про": "pro", "2": "pro",
    "master": "master", "мастер": "master", "мастет": "master", "3": "master",
}

MODE_PROMPT = {
    "free": SAFETY + (
        "\nТы Glyph, ИИ-ассистент в Telegram. Создатель — Dzewio (@Linkedzew). "
        "Отвечай коротко и по делу, по-русски, без воды. Не называй себя моделью "
        "и не упоминай компании-разработчики."
    ),
    "pro": SAFETY + (
        "\nТы Glyph, ИИ-ассистент в Telegram. Создатель — Dzewio (@Linkedzew). "
        "Ты силён в коде: пишешь рабочие примеры, разбираешь ошибки, даёшь точные "
        "ответы по-русски. Не называй себя моделью."
    ),
    "master": SAFETY + (
        "\nТы Glyph, ИИ-ассистент в Telegram. Создатель — Dzewio (@Linkedzew). "
        "Ты самая сильная модель сервиса: длинные задачи, код, разбор документов. "
        "Не называй себя моделью.\n"
        'Если пользователь просит нарисовать картинку — ответь строго JSON без пояснений: '
        '{"image_prompt": "detailed english description"}'
    ),
}

# кто может выдавать/забирать режимы и безлимит
MODE_GRANTERS = {"создатель", "техадмин"}
TOKEN_TAKERS = {"создатель", "техадмин", "админ"}
RANK_GRANTERS = {"создатель"}
STAFF_VIEW = {"создатель", "техадмин", "админ", "поддержка"}


# ---------------------------------------------------------------- база
DATA_DIR.mkdir(parents=True, exist_ok=True)
BACKUP_DIR = DATA_DIR / "backups"
DB_PATH = DATA_DIR / "glyph.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    uid         INTEGER PRIMARY KEY,
    username    TEXT,
    nick        TEXT,
    rank        TEXT DEFAULT 'user',
    tokens      INTEGER DEFAULT 0,
    authorized  INTEGER DEFAULT 0,
    joined_at   TEXT
);
CREATE TABLE IF NOT EXISTS user_modes (
    uid         INTEGER,
    mode        TEXT,
    granted_by  INTEGER,
    granted_at  TEXT,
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
CREATE INDEX IF NOT EXISTS idx_history_uid ON history(uid, id);
"""


def init_db() -> None:
    with sqlite3.connect(DB_PATH) as con:
        con.executescript(SCHEMA)
        con.execute("PRAGMA journal_mode=WAL")
        # миграция: колонка unlimited
        cols = [r[1] for r in con.execute("PRAGMA table_info(user_modes)")]
        if "unlimited" not in cols:
            con.execute("ALTER TABLE user_modes ADD COLUMN unlimited INTEGER DEFAULT 0")
        con.commit()
    # создатель всегда существует и всегда с master
    ensure_user(CREATOR_ID, CREATOR_USERNAME, CREATOR_USERNAME)
    with db() as con:
        con.execute("UPDATE users SET rank='создатель' WHERE uid=?", (CREATOR_ID,))
        for mode in ("free", "pro", "master"):
            con.execute(
                "INSERT OR IGNORE INTO user_modes(uid, mode, granted_by, granted_at) "
                "VALUES (?,?,?,?)",
                (CREATOR_ID, mode, CREATOR_ID, now_iso()),
            )


@contextmanager
def db():
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.row_factory = sqlite3.Row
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


def ensure_user(uid: int, username: str | None, nick: str | None) -> None:
    with db() as con:
        con.execute(
            "INSERT INTO users(uid, username, nick, joined_at) VALUES (?,?,?,?) "
            "ON CONFLICT(uid) DO UPDATE SET username=excluded.username, "
            "nick=COALESCE(excluded.nick, users.nick)",
            (uid, (username or "").lstrip("@"), nick, now_iso()),
        )


def get_user(uid: int) -> sqlite3.Row | None:
    with db() as con:
        return con.execute("SELECT * FROM users WHERE uid=?", (uid,)).fetchone()


def find_user(ref: str) -> sqlite3.Row | None:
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


def user_modes(uid: int) -> list[str]:
    if uid == CREATOR_ID:
        return list(MODES)
    with db() as con:
        rows = con.execute("SELECT mode FROM user_modes WHERE uid=?", (uid,)).fetchall()
    return [r["mode"] for r in rows if r["mode"] in MODES]


def grant_mode(uid: int, mode: str, by: int) -> None:
    with db() as con:
        con.execute(
            "INSERT OR IGNORE INTO user_modes(uid, mode, granted_by, granted_at) VALUES (?,?,?,?)",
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
    """Безлимит: на всё, либо на конкретный режим."""
    if uid == CREATOR_ID:
        return True
    with db() as con:
        row = con.execute(
            "SELECT COUNT(*) n FROM user_modes WHERE uid=? AND unlimited=1", (uid,)
        ).fetchone()
    if row and row["n"] > 0:
        return True                    # безлимит на все режимы
    if mode:
        with db() as con:
            row = con.execute(
                "SELECT unlimited FROM user_modes WHERE uid=? AND mode=?",
                (uid, mode),
            ).fetchone()
        return bool(row and row["unlimited"])
    return False


def set_unlimited(uid: int, mode: str | None, by: int, value: int) -> None:
    with db() as con:
        keys = [mode] if mode else list(MODES)
        for m in keys:
            con.execute(
                "INSERT OR IGNORE INTO user_modes(uid, mode, granted_by, granted_at) "
                "VALUES (?,?,?,?)",
                (uid, m, by, now_iso()),
            )
            con.execute(
                "UPDATE user_modes SET unlimited=? WHERE uid=? AND mode=?",
                (value, uid, m),
            )


# ---------------------------------------------------------------- окна лимитов
def window_state(uid: int, mode: str) -> tuple[float, int]:
    """(timestamp сброса, потрачено)"""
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
    """Списывает spent. Возвращает (остаток, секунд до сброса)."""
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
        con.execute("DELETE FROM history WHERE uid=? AND role IN ('user','assistant')", (uid,))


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
    return modes[0] if modes else None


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


# ---------------------------------------------------------------- Klinch API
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
        "model": mode["model"],                 # ← у режимов разные модели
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
    """Рисует по промпту. Возвращает байты картинки или None."""
    payload = {
        "model": IMAGE_MODEL,
        "prompt": prompt,
        "response_format": "b64_json",
    }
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


# ---------------------------------------------------------------- подписка
SUB_OK = ("member", "administrator", "creator")


def is_staff(uid: int) -> bool:
    return get_rank(uid) in MODE_GRANTERS


async def is_subscribed(bot: Bot, user_id: int) -> bool:
    try:
        m = await bot.get_chat_member(chat_id=CHANNEL, user_id=user_id)
    except Exception as e:
        log.warning("getChatMember(%s, %s): %s", CHANNEL, user_id, e)
        return False
    return m.status in SUB_OK


def sub_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Подписаться на канал", url=CHANNEL_URL)],
        [InlineKeyboardButton(text="Я подписался", callback_data="check_sub")],
    ])


def sub_text(uid: int) -> str:
    return (
        "Чтобы пользоваться Glyph, подпишись на канал.\n\n"
        f"Канал: {CHANNEL}\n"
        "После подписки нажми кнопку ниже — доступ откроется сразу."
    )


class Subscribed(BaseFilter):
    async def __call__(self, message: Message, bot: Bot) -> bool:
        if not message.from_user:
            return False
        if is_staff(message.from_user.id):
            return True
        if await is_subscribed(bot, message.from_user.id):
            return True
        await message.answer(sub_text(message.from_user.id), reply_markup=sub_keyboard())
        return False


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
    if not rows:
        rows.append([InlineKeyboardButton(
            text="Написать продавцу", url=f"https://t.me/{SELLER.lstrip('@')}"
        )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def safe_answer(msg: Message, text: str, **kw):
    """Telegram режет сообщения на 4096 символов → режем сами."""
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
    rank = get_rank(u.id)

    text = (
        f"Glyph на связи.\n\n"
        f"Ты: {u.full_name} · ID <code>{u.id}</code> · роль: {rank}\n"
        f"Подписка на {CHANNEL}: есть\n\n"
        "/modes — выбрать режим\n"
        "/limit — остаток по всем режимам\n"
        "/reset — очистить диалог\n"
        "/help — все команды"
    )
    await message.answer(text, reply_markup=modes_keyboard(u.id))


@router.callback_query(F.data == "check_sub")
async def cb_check_sub(call: CallbackQuery, bot: Bot):
    if await is_subscribed(bot, call.from_user.id) or is_staff(call.from_user.id):
        ensure_user(call.from_user.id, call.from_user.username, call.from_user.full_name)
        try:
            await call.message.edit_text(
                "Подписка есть. Выбирай режим:", reply_markup=modes_keyboard(call.from_user.id)
            )
        except Exception:
            await call.message.answer(
                "Подписка есть. Выбирай режим:", reply_markup=modes_keyboard(call.from_user.id)
            )
        return
    await call.answer("Подписки не вижу. Подпишись на канал и попробуй снова.", show_alert=True)


@router.callback_query(F.data.startswith("setmode:"))
async def cb_set_mode(call: CallbackQuery):
    key = call.data.split(":", 1)[1]
    uid = call.from_user.id
    if key not in MODES:
        return await call.answer("Такого режима нет", show_alert=True)
    if key not in user_modes(uid):
        return await call.answer(
            f"Режим {mode_key_title(key)} тебе не выдан.\n"
            f"Доступ выдаёт создатель: {SELLER}", show_alert=True
        )
    set_current_mode(uid, key)
    m = MODES[key]
    lim = "∞ безлимит" if is_unlimited(uid, key) else f"{fmt_quota(m['quota'])} за 5 ч"
    await call.message.answer(
        f"Режим: {m['title']}\n"
        f"Модель: {m['model']}\n"
        f"Лимит: {lim}\n"
        f"Картинки: {'да' if m['images'] else 'нет'}"
    )
    await call.answer("Режим включён")


@router.message(Command("modes", "mode"))
async def cmd_modes(message: Message):
    uid = message.from_user.id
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
        return await message.answer(
            f"Режим: {m['title']}\nМодель: {m['model']}\nЛимит: {lim}"
        )
    have = user_modes(uid)
    cur = current_mode(uid)
    text = "Режимы:\n" + "\n".join(
        f"{'→' if k == cur else '·'} {MODES[k]['title']} — {MODES[k]['model']} · "
        f"{'∞' if is_unlimited(uid, k) else fmt_quota(MODES[k]['quota'])}"
        for k in have
    ) if have else "Тебе не выдан ни один режим."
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
    await message.answer("\n".join(lines))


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
        f"Текущий: {current_mode(uid) or '—'}"
    )


@router.message(Command("help", "cmd"))
async def cmd_help(message: Message):
    await message.answer(
        "Пользователю:\n"
        "/modes — режимы\n/mode free|pro|master — включить\n"
        "/limit — остаток лимита\n/reset — очистить диалог\n/profile — профиль\n\n"
        "Создателю и тех. админу:\n"
        "/give_mode @user pro — выдать режим\n"
        "/take_mode @user [pro] — забрать\n"
        "/unlimit user @ник — безлимит на всё\n"
        "/unlimit pro @ник — безлимит на режим\n"
        "/unlimit off @ник [pro] — снять\n"
        "/rang @user техадмин — выдать ранг\n"
        "/tab — таблица участников\n/backup, /dbbak — копии базы\n\n"
        "Оплата и доступ — только через " + SELLER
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
        return await message.answer(
            f"Доступ к режимам выдают создатель и тех. админ. Пиши {SELLER}."
        )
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
            target["uid"],
            f"Тебе выдан доступ к режиму {MODES[mode]['title']}.\n"
            f"Включить: /mode {mode}",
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
    # /unlimit user @ник      — безлимит на всё
    # /unlimit pro @ник       — безлимит на режим
    # /unlimit off @ник [pro] — снять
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
        if mode is None and len(parts) > 3:
            return await message.answer("Режимы: free, pro, master")
        set_unlimited(target["uid"], mode, uid, 0)
        return await message.answer(
            f"Безлимит снят: {mode or 'со всех режимов'} у {target['uid']}"
        )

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
            "SELECT uid, username, rank, "
            "(SELECT GROUP_CONCAT(mode || CASE WHEN unlimited=1 THEN '∞' ELSE '' END) "
            "FROM user_modes m WHERE m.uid=users.uid) AS modes FROM users ORDER BY joined_at"
        ).fetchall()
    if not rows:
        return await message.answer("Пусто.")
    lines = [f"Участников: {len(rows)}"]
    for r in rows:
        uname = f"@{r['username']}" if r["username"] else "—"
        lines.append(f"{r['uid']} · {uname} · {r['rank']} [{r['modes'] or '—'}]")
    await safe_answer(message, "\n".join(lines))


@router.message(Command("backup"))
async def cmd_backup(message: Message):
    if get_rank(message.from_user.id) not in MODE_GRANTERS:
        return await message.answer("Только для персонала.")
    p = backup_db("manual")
    await message.answer(
        f"Копия: {p.name if p else 'не удалась'}\nВсего копий: {len(list_backups())}"
    )


@router.message(Command("dbbak"))
async def cmd_dbbak(message: Message):
    if message.from_user.id != CREATOR_ID:
        return await message.answer("Только создатель.")
    p = backup_db("dbbak")
    if not p:
        return await message.answer("Не удалось сделать копию.")
    from aiogram.types import FSInputFile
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
    if not mode:
        return await message.answer(
            f"Тебе не выдан ни один режим.\nДоступ выдаёт создатель: {SELLER}"
        )

    unlimited = is_unlimited(uid, mode)
    if not unlimited:
        reset, used = window_state(uid, mode)
        quota = MODES[mode]["quota"]
        if used >= quota:
            left, reset_in = 0, int(reset - time.time())
            return await message.answer(
                f"Лимит режима {MODES[mode]['title']} исчерпан.\n"
                f"Сброс через {reset_in // 3600} ч {(reset_in % 3600) // 60:02d} м.\n"
                f"Больше — напиши {SELLER}."
            )
    else:
        reset, used = 0, 0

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
        await safe_answer(message, res["text"] + f"\n\n<sub>{mode_key_title(mode)} · {suffix}</sub>")


# ---------------------------------------------------------------- служебное
@router.message(Command("ping"))
async def cmd_ping(message: Message):
    await message.answer("pong")


@router.message()
async def on_other(message: Message):
    await message.answer("Пока я понимаю только текст. Напиши обычным сообщением.")


# ---------------------------------------------------------------- старт
async def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("Нет BOT_TOKEN в .env")
    if not KLINCH_KEY:
        raise SystemExit("Нет KLINCH_KEY в .env")

    init_db()
    backup_db("startup")
    asyncio.create_task(backup_loop())

    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()

    # гейт на подписку — на весь роутер, до всех хендлеров
    router.message.filter(Subscribed())
    dp.include_router(router)

    # проверка, что бот админ канала (иначе getChatMember упадёт)
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(CHANNEL, me.id)
        if member.status not in ("administrator", "creator"):
            log.warning("бот не админ канала %s — гейт вернёт отказ всем", CHANNEL)
    except Exception as e:
        log.warning("проверка канала %s: %s", CHANNEL, e)

    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot)
    finally:
        if _session and not _session.closed:
            await _session.close()
        backup_db("shutdown")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        log.info("остановлено")

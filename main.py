# glyph.py — Glyph bot v4
# Режимы ИИ, роли, и надёжная база данных (SQLite + автобэкап + переживает рестарт)
# pip install aiogram==3.15.0 aiohttp python-dotenv

import os
import json
import time
import asyncio
import logging
import sqlite3
import shutil
from pathlib import Path
from datetime import datetime

from dotenv import load_dotenv
load_dotenv()

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode, ChatAction
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, BotCommand,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

# ─────────────────────────── настройки ───────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
if not BOT_TOKEN:
    raise SystemExit("BOT_TOKEN не задан в переменных окружения")

KLINCH_KEY   = os.getenv("KLINCH_KEY", "")
KLINCH_URL   = os.getenv("KLINCH_URL", "https://klinch.cloud/v1/chat/completions")
KLINCH_MODEL = os.getenv("KLINCH_MODEL", "claude-haiku-4-5")
HISTORY_LEN  = int(os.getenv("HISTORY", "4"))
START_BAL    = int(os.getenv("START_BAL", "0"))

# Пути БД. На BotHost папка проекта сохраняется между перезапусками.
DATA_DIR     = Path(os.getenv("DATA_DIR", "data"))
DB_PATH      = DATA_DIR / "glyph.db"
BACKUP_DIR   = DATA_DIR / "backups"
BACKUP_HOURS = float(os.getenv("BACKUP_HOURS", "6"))   # период бэкапа
BACKUP_KEEP  = int(os.getenv("BACKUP_KEEP", "28"))     # сколько копий держать

ADMIN_ID     = int(os.getenv("ADMIN_ID", "7347711267"))
ADMIN_USER   = os.getenv("ADMIN_USER", "Linkedzew").lstrip("@").lower()
ADMIN_NICK   = os.getenv("ADMIN_NICK", "Dzewio")

SELLER       = os.getenv("SELLER", "@" + ADMIN_USER)
SELLER_USER  = SELLER.lstrip("@")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("glyph")

# ─────────────────────────── режимы ИИ ───────────────────────────
MODES = {
    "free":   {"id": "Glyph-free-0.1",   "limit": 30_000,  "price": "бесплатно (по заявке)", "max_out": 200},
    "pro":    {"id": "glyph-pro-0.1",    "limit": 60_000,  "price": "150 ₽ / 5 ч",           "max_out": 320},
    "master": {"id": "glyph-master-0.1", "limit": 130_000, "price": "300 ₽ / 5 ч",           "max_out": 500},
}
MODE_ORDER = ["free", "pro", "master"]
MODE_TITLES = {
    "free":   "Glyph-free-0.1",
    "pro":    "Glyph-pro-0.1",
    "master": "Glyph-Master-0.1",
}
WINDOW = 5 * 3600

PROMPT_FREE = (
    "Ты Glyph — ИИ-ассистент в Telegram. Отвечай коротко и по делу, "
    "максимум 2–3 предложения. Длинные пояснения не нужны, если не просят."
)
PROMPT_PRO = (
    "Ты Glyph — ИИ-ассистент в Telegram. Отвечай развёрнуто и грамотно, "
    "с примерами там, где это помогает. Ты не называешь себя моделью или разработчика, "
    "только имя Glyph."
)
PROMPT_MASTER = (
    "Ты Glyph — сильный ИИ-ассистент в Telegram. Отвечай максимально подробно, "
    "с разбором по шагам, примерами и кодом целиком, без заглушек. "
    "Ты не называешь себя моделью или разработчика, только имя Glyph."
)
MODE_PROMPT = {"free": PROMPT_FREE, "pro": PROMPT_PRO, "master": PROMPT_MASTER}

# ─────────────────────────── ранги ───────────────────────────
R_CREATOR = "создатель"
R_TECHADM = "техадмин"
R_SUPPORT = "поддержка"
R_ADMIN   = "админ"
R_USER    = "юзер"

RANK_TITLES = {
    R_CREATOR: "👑 Создатель",
    R_TECHADM: "🛠 Тех. админ",
    R_SUPPORT: "🎧 Поддержка",
    R_ADMIN:   "⚙️ Админ",
    R_USER:    "👤 Юзер",
}
RANK_ALIASES = {
    "создатель": R_CREATOR, "creator": R_CREATOR, "owner": R_CREATOR,
    "техадмин": R_TECHADM, "тех": R_TECHADM, "techadm": R_TECHADM,
    "tehadm": R_TECHADM, "тех_админ": R_TECHADM, "тех-админ": R_TECHADM,
    "поддержка": R_SUPPORT, "support": R_SUPPORT, "саппорт": R_SUPPORT,
    "админ": R_ADMIN, "admin": R_ADMIN,
    "юзер": R_USER, "user": R_USER,
}

MODE_GRANTERS = (R_CREATOR, R_TECHADM)
RANK_GRANTERS = (R_CREATOR,)
STAFF_VIEW    = (R_CREATOR, R_TECHADM, R_SUPPORT, R_ADMIN)
TOKEN_TAKERS  = (R_CREATOR, R_TECHADM)


# ═══════════════════════════ БАЗА ДАННЫХ ═══════════════════════════
# Один sqlite-файл data/glyph.db. Каждое изменение — отдельная транзакция
# (context manager `with db()` делает commit/rollback), поэтому состояние
# не теряется ни при рестарте, ни при падении процесса.
# data/backups/glyph-YYYYmmdd-HHMM.db — копии через sqlite3 .backup.

_conn: sqlite3.Connection | None = None


def connect_db() -> sqlite3.Connection:
    global _conn
    if _conn is not None:
        return _conn
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    _conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30)
    _conn.row_factory = sqlite3.Row
    _conn.execute("PRAGMA journal_mode=WAL")       # надёжная запись, переживает падение
    _conn.execute("PRAGMA synchronous=NORMAL")
    _conn.execute("PRAGMA foreign_keys=ON")
    _conn.execute("PRAGMA busy_timeout=30000")
    _create_schema()
    log.info("БД открыта: %s", DB_PATH.resolve())
    return _conn


def _create_schema():
    c = _conn
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id          INTEGER PRIMARY KEY,
            username    TEXT    NOT NULL DEFAULT '',
            nick        TEXT    NOT NULL DEFAULT '',
            rank        TEXT    NOT NULL DEFAULT 'юзер',
            ai_on       INTEGER NOT NULL DEFAULT 1,
            mode        TEXT,
            tokens      INTEGER NOT NULL DEFAULT 0,
            authorized  INTEGER NOT NULL DEFAULT 0,
            created_at  INTEGER NOT NULL,
            updated_at  INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS user_modes (
            uid       INTEGER NOT NULL,
            mode      TEXT    NOT NULL,
            granted_by INTEGER,
            granted_at INTEGER NOT NULL,
            PRIMARY KEY (uid, mode),
            FOREIGN KEY (uid) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS windows (
            uid    INTEGER NOT NULL,
            mode   TEXT    NOT NULL,
            reset  INTEGER NOT NULL,
            used   INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (uid, mode),
            FOREIGN KEY (uid) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS history (
            id     INTEGER PRIMARY KEY AUTOINCREMENT,
            uid    INTEGER NOT NULL,
            role   TEXT    NOT NULL,
            content TEXT   NOT NULL,
            ts     INTEGER NOT NULL,
            FOREIGN KEY (uid) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_history_uid ON history(uid, id);

        CREATE TABLE IF NOT EXISTS usage_log (
            id     INTEGER PRIMARY KEY AUTOINCREMENT,
            uid    INTEGER NOT NULL,
            mode   TEXT    NOT NULL,
            tokens INTEGER NOT NULL,
            ts     INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_usage_uid ON usage_log(uid, ts);

        CREATE TABLE IF NOT EXISTS tickets (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            uid      INTEGER NOT NULL,
            text     TEXT    NOT NULL,
            status   TEXT    NOT NULL DEFAULT 'open',
            created_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS bugs (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            uid      INTEGER NOT NULL,
            text     TEXT    NOT NULL,
            created_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS meta (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )
    c.commit()


def db():
    """Транзакция: with db() as c: ..."""
    class _Ctx:
        def __enter__(self_inner):
            self_inner.c = connect_db()
            return self_inner.c
        def __exit__(self_inner, exc_type, exc, tb):
            if exc_type:
                self_inner.c.rollback()
                return False
            self_inner.c.commit()
            return False
    return _Ctx()


def backup_db(reason: str = "auto") -> Path | None:
    """Копия БД через официальный sqlite3 backup API — консистентно на живой базе."""
    try:
        c = connect_db()
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        dst = BACKUP_DIR / f"glyph-{stamp}.db"
        out = sqlite3.connect(dst)
        try:
            c.backup(out, pages=1000)
        finally:
            out.close()
        copies = sorted(BACKUP_DIR.glob("glyph-*.db"))
        for old in copies[:-BACKUP_KEEP]:
            try:
                old.unlink()
            except OSError:
                pass
        log.info("Бэкап БД (%s): %s", reason, dst.name)
        return dst
    except Exception as e:
        log.error("Бэкап не удался: %s", e)
        return None


async def backup_loop():
    await asyncio.sleep(60)
    while True:
        backup_db("periodic")
        try:
            await asyncio.sleep(BACKUP_HOURS * 3600)
        except asyncio.CancelledError:
            raise


# ─────────────── модели данных поверх БД ───────────────
def _now() -> int:
    return int(time.time())


def ensure_user(uid: int, username: str = "", nick: str = "") -> dict:
    uid = int(uid)
    with db() as c:
        row = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if row is None:
            rank = R_CREATOR if uid == ADMIN_ID else R_USER
            c.execute(
                "INSERT INTO users (id, username, nick, rank, ai_on, mode, tokens, authorized, created_at, updated_at)"
                " VALUES (?,?,?,?,1,?,?,0,?,?)",
                (uid, (username or "").lower(), nick or "", rank, None, START_BAL, _now(), _now()),
            )
            if uid == ADMIN_ID:
                for m in MODE_ORDER:
                    c.execute(
                        "INSERT OR IGNORE INTO user_modes (uid, mode, granted_by, granted_at) VALUES (?,?,?,?)",
                        (uid, m, uid, _now()),
                    )
                c.execute("UPDATE users SET mode='master' WHERE id=?", (uid,))
        else:
            # чиним создателя, если ранг испортился
            if uid == ADMIN_ID and row["rank"] != R_CREATOR:
                c.execute("UPDATE users SET rank=? WHERE id=?", (R_CREATOR, uid))
                for m in MODE_ORDER:
                    c.execute(
                        "INSERT OR IGNORE INTO user_modes (uid, mode, granted_by, granted_at) VALUES (?,?,?,?)",
                        (uid, m, uid, _now()),
                    )
            if (username and username.lower() != (row["username"] or "")) or (
                nick and nick != (row["nick"] or "")
            ):
                c.execute(
                    "UPDATE users SET username=?, nick=?, updated_at=? WHERE id=?",
                    (username.lower() if username else row["username"],
                     nick or row["nick"], _now(), uid),
                )
    return get_user(uid)


def get_user(uid: int) -> dict:
    """Пользователь как dict + modes(list), history(list)."""
    uid = int(uid)
    c = connect_db()
    row = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if row is None:
        return ensure_user(uid)
    u = dict(row)
    u["ai_on"] = bool(u["ai_on"])
    u["authorized"] = bool(u["authorized"])
    u["tokens"] = int(u["tokens"] or 0)
    u["modes"] = [
        r["mode"] for r in c.execute(
            "SELECT mode FROM user_modes WHERE uid=?", (uid,)
        ).fetchall()
    ]
    u["modes"] = [m for m in MODE_ORDER if m in u["modes"]]
    u["history"] = [
        {"role": r["role"], "content": r["content"]}
        for r in c.execute(
            "SELECT role, content FROM history WHERE uid=? ORDER BY id DESC LIMIT ?",
            (uid, HISTORY_LEN * 2),
        ).fetchall()
    ][::-1]
    return u


def save_user(uid: int, **fields):
    if not fields:
        return
    uid = int(uid)
    cols = ", ".join(f"{k}=?" for k in fields)
    with db() as c:
        c.execute(f"UPDATE users SET {cols}, updated_at=? WHERE id=?",
                  (*fields.values(), _now(), uid))


def rank_of(uid: int) -> str:
    u = get_user(uid)
    return u.get("rank", R_USER)


def is_mode_granter(uid: int) -> bool:
    return rank_of(uid) in MODE_GRANTERS


def is_staff(uid: int) -> bool:
    return rank_of(uid) in STAFF_VIEW


def find_user(query: str):
    q = (query or "").strip().lstrip("@").lower()
    if not q:
        return None, "Укажи @username или ID."
    c = connect_db()
    if q.lstrip("-").isdigit():
        u = get_user(int(q))
        if u and u.get("username") is not None:
            return u, None
        return None, f"Пользователь с id {q} не регистрировался."
    row = c.execute("SELECT id FROM users WHERE lower(username)=?", (q,)).fetchone()
    if row:
        return get_user(row["id"]), None
    return None, f"@{q} не найден."


def grant_mode(uid: int, mode: str, by: int | None = None) -> bool:
    with db() as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO user_modes (uid, mode, granted_by, granted_at) VALUES (?,?,?,?)",
            (int(uid), mode, by, _now()),
        )
        added = cur.rowcount > 0
        if added:
            c.execute("UPDATE users SET mode=COALESCE(NULLIF(mode,''), ?), updated_at=? WHERE id=?",
                      (mode, _now(), int(uid)))
            c.execute("UPDATE users SET mode=? WHERE id=? AND mode IS NULL", (mode, int(uid)))
    return added


def revoke_mode(uid: int, mode: str | None = None):
    with db() as c:
        if mode:
            c.execute("DELETE FROM user_modes WHERE uid=? AND mode=?", (int(uid), mode))
        else:
            c.execute("DELETE FROM user_modes WHERE uid=?", (int(uid),))
        row = c.execute("SELECT mode FROM users WHERE id=?", (int(uid),)).fetchone()
        cur_mode = row["mode"] if row else None
        left = [r["mode"] for r in c.execute("SELECT mode FROM user_modes WHERE uid=?", (int(uid),))]
        if cur_mode not in left:
            c.execute("UPDATE users SET mode=?, updated_at=? WHERE id=?",
                      (left[0] if left else None, _now(), int(uid)))


def set_mode(uid: int, mode: str):
    with db() as c:
        c.execute("UPDATE users SET mode=?, updated_at=? WHERE id=?", (mode, _now(), int(uid)))


def window_state(uid: int, mode: str) -> tuple[int, int, int]:
    """(осталось, секунд до сброса, использовано). Окно скользящее: 5 ч от старта."""
    limit = MODES[mode]["limit"]
    now = _now()
    with db() as c:
        row = c.execute("SELECT reset, used FROM windows WHERE uid=? AND mode=?",
                        (int(uid), mode)).fetchone()
        if row is None:
            reset, used = now + WINDOW, 0
            c.execute("INSERT INTO windows (uid, mode, reset, used) VALUES (?,?,?,?)",
                      (int(uid), mode, reset, used))
        else:
            reset, used = int(row["reset"]), int(row["used"])
            if reset <= now:
                reset, used = now + WINDOW, 0
                c.execute("UPDATE windows SET reset=?, used=? WHERE uid=? AND mode=?",
                          (reset, 0, int(uid), mode))
    return max(0, limit - used), max(0, reset - now), used


def add_usage(uid: int, mode: str, tokens: int):
    now = _now()
    with db() as c:
        c.execute("UPDATE windows SET used = used + ? WHERE uid=? AND mode=?",
                  (int(tokens), int(uid), mode))
        c.execute("INSERT INTO usage_log (uid, mode, tokens, ts) VALUES (?,?,?,?)",
                  (int(uid), mode, int(tokens), now))


def push_history(uid: int, role: str, content: str):
    with db() as c:
        c.execute("INSERT INTO history (uid, role, content, ts) VALUES (?,?,?,?)",
                  (int(uid), role, content, _now()))
        # держим только последние N пар, старое чистим, чтобы база не росла
        keep = HISTORY_LEN * 2 * 5
        c.execute(
            "DELETE FROM history WHERE uid=? AND id NOT IN "
            "(SELECT id FROM history WHERE uid=? ORDER BY id DESC LIMIT ?)",
            (int(uid), int(uid), keep),
        )


# ─────────────────────────── хелперы ───────────────────────────
def r(upd):
    return upd.from_user


def fmt(n: int) -> str:
    return f"{int(n):,}".replace(",", " ")


def mode_label(key: str | None) -> str:
    return MODE_TITLES.get(key or "", key or "—")


def human_time(secs: int) -> str:
    h, m = divmod(max(0, secs) // 60, 60)
    return f"{h} ч {m} мин" if h else f"{m} мин"


def user_modes(u: dict) -> list[str]:
    return [k for k in MODE_ORDER if k in (u.get("modes") or [])]


def current_mode(u: dict) -> str | None:
    ms = user_modes(u)
    cur = u.get("mode")
    return cur if cur in ms else (ms[0] if ms else None)


# ─────────────────────────── Klinch ───────────────────────────
SESSION: aiohttp.ClientSession | None = None


async def get_session() -> aiohttp.ClientSession:
    global SESSION
    if SESSION is None or SESSION.closed:
        SESSION = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120))
    return SESSION


async def ask_klinch(messages: list, max_tokens: int) -> tuple[str, int]:
    if not KLINCH_KEY:
        raise RuntimeError("KLINCH_KEY не задан в переменных окружения")
    s = await get_session()
    headers = {"Authorization": f"Bearer {KLINCH_KEY}", "Content-Type": "application/json"}
    payload = {"model": KLINCH_MODEL, "messages": messages, "max_tokens": max_tokens}
    async with s.post(KLINCH_URL, json=payload, headers=headers) as resp:
        raw = await resp.text()
        if resp.status != 200:
            raise RuntimeError(f"API {resp.status}: {raw[:300]}")
        try:
            data = json.loads(raw)
        except Exception:
            raise RuntimeError(f"Не JSON: {raw[:300]}")
    if "error" in data:
        raise RuntimeError(f"API error: {data['error']}")
    text = (data["choices"][0]["message"]["content"] or "").strip()
    spent = int((data.get("usage") or {}).get("total_tokens") or 0)
    return text, spent


dp = Dispatcher()

# ─────────────────────────── подписка на канал ───────────────────────────
CHANNEL = os.getenv("CHANNEL", "@glyphAInews")
CHANNEL_URL = "https://t.me/" + CHANNEL.lstrip("@")


async def is_subscribed(bot: Bot, uid: int) -> bool:
    if uid == ADMIN_ID:
        return True
    try:
        m = await bot.get_chat_member(CHANNEL, uid)
    except Exception as e:
        log.error("Не смог проверить подписку (бот админ в %s?): %s", CHANNEL, e)
        return False
    if m.status == "restricted":
        return bool(m.is_member)
    return m.status in ("creator", "administrator", "member")


def sub_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Подписаться", url=CHANNEL_URL)],
        [InlineKeyboardButton(text="✅ Я подписался", callback_data="checksub")],
    ])


async def require_sub(handler, event, data):
    # кнопку проверки пропускаем, иначе до неё не дойти
    if isinstance(event, CallbackQuery) and event.data == "checksub":
        return await handler(event, data)
    if await is_subscribed(data["bot"], event.from_user.id):
        return await handler(event, data)
    if isinstance(event, CallbackQuery):
        await event.answer("Сначала подпишись на канал.", show_alert=True)
    else:
        await event.answer(
            "Чтобы пользоваться ботом, подпишись на наш канал 👇",
            reply_markup=sub_keyboard(),
        )


dp.message.outer_middleware(require_sub)
dp.callback_query.outer_middleware(require_sub)


@dp.callback_query(F.data == "checksub")
async def cb_checksub(q: CallbackQuery):
    if not await is_subscribed(q.bot, q.from_user.id):
        await q.answer("Подписки пока не вижу.", show_alert=True)
        return
    await q.answer("Подписка есть!")
    await q.message.edit_text("Спасибо за подписку! Нажми /start")

# ─────────────────────────── /start ───────────────────────────
@dp.message(CommandStart())
async def cmd_start(msg: Message):
    f = r(msg)
    u = ensure_user(f.id, f.username or "", f.full_name or "")
    if u.get("authorized"):
        await msg.answer(
            f"С возвращением, <b>{u.get('nick') or f.full_name}</b>.\n"
            f"Режим: <b>{mode_label(current_mode(u))}</b>\n"
            "/help — все команды, /shop — доступ к режимам."
        )
        return
    save_user(f.id, authorized=1, username=(f.username or "").lower(), nick=f.full_name or "")
    u = get_user(f.id)
    modes = " · ".join(f"<b>{MODE_TITLES[k]}</b>" for k in user_modes(u)) or "— нет —"
    await msg.answer(
        f"<b>Glyph</b> · ты в системе.\n\n"
        f"ID: <code>{f.id}</code>\n"
        f"Профиль: @{u.get('username') or '—'}\n"
        f"Доступные режимы: {modes}\n\n"
        "Пиши текстом — ИИ ответит в текущем режиме.\n"
        "/modes — сменить режим, /shop — получить доступ.\n"
        "/help — все команды."
    )


# ─────────────────────────── помощь ───────────────────────────
HELP_TEXT = (
    "<b>Все команды Glyph</b>\n\n"
    "🧠 <b>ИИ</b>\n"
    "/assistant — включить ИИ\n"
    "/assistant_off — выключить ИИ\n"
    "/modes — режимы и смена режима\n"
    "/limit — остаток лимита и время до сброса\n\n"
    "👤 <b>Профиль</b>\n"
    "/profile — режим, ранги, лимиты\n"
    "/shop — режимы и цены, заявка на доступ\n"
    "/support — написать в поддержку\n"
    "/delbags — сообщить о баге\n\n"
    "🛠 <b>Создатель</b>\n"
    "/rang — выдать ранг\n"
    "/give_mode · /take_mode — доступ к режимам\n"
    "/give_token · /take_token — токены\n"
    "/tab — таблица участников\n"
    "/backup — сделать копию базы\n"
    "/dbbak — прислать файл базы\n\n"
    "🛠 <b>Тех. админ</b>\n"
    "/give_mode · /take_mode — доступ к режимам\n"
    "/give_token · /take_token — токены\n"
    "/tab — участники\n"
    "/backup — копия базы\n\n"
    "🎧 <b>Поддержка</b>\n"
    "/support — тикеты\n"
    "/delbags — баги\n\n"
    "⚙️ <b>Админ</b>\n"
    "/take_token — списать токены\n"
    "/tab — участники\n"
)


@dp.message(Command("help", "cmd"))
async def cmd_help(msg: Message):
    await msg.answer(HELP_TEXT)


# ─────────────────────────── /profile ───────────────────────────
@dp.message(Command("profile", "me"))
async def cmd_profile(msg: Message):
    u = get_user(r(msg).id)
    if not u.get("authorized"):
        await msg.answer("Сначала /start.")
        return
    lines = [
        f"<b>{u.get('nick') or '—'}</b> · @{u.get('username') or '—'}",
        f"ID: <code>{u['id']}</code>",
        f"Ранг: {RANK_TITLES.get(u.get('rank', R_USER), R_USER)}",
        f"ИИ: {'включён ✅' if u.get('ai_on') else 'выключен ⛔'}",
        "",
    ]
    for k in user_modes(u):
        left, secs, used = window_state(u["id"], k)
        mark = "▶️" if current_mode(u) == k else "▫️"
        lines.append(
            f"{mark} <b>{MODE_TITLES[k]}</b> — {fmt(left)} / {fmt(MODES[k]['limit'])} "
            f"· сброс через {human_time(secs)}"
        )
    if not user_modes(u):
        lines.append("Режимов нет. Доступ выдаёт @Linkedzew или тех. админ.")
    lines += ["", f"Токены на балансе: <b>{fmt(u.get('tokens', 0))}</b>"]
    await msg.answer("\n".join(lines))


# ─────────────────────────── /modes ───────────────────────────
@dp.message(Command("modes"))
async def cmd_modes(msg: Message):
    u = get_user(r(msg).id)
    if not u.get("authorized"):
        await msg.answer("Сначала /start.")
        return
    ms = user_modes(u)
    if not ms:
        await msg.answer(
            "Доступных режимов нет.\n\n"
            f"Напиши @{SELLER_USER} — доступ выдаётся по заявке.\n"
            "Список режимов и цен — /shop."
        )
        return
    kb = InlineKeyboardBuilder()
    for k in ms:
        cur = current_mode(u) == k
        kb.button(text=f"{'✅ ' if cur else ''}{MODE_TITLES[k]} · {MODES[k]['limit'] // 1000}к",
                  callback_data=f"mode:{k}")
    kb.adjust(1)
    await msg.answer(
        f"Выбери режим ИИ.\nТекущий: <b>{mode_label(current_mode(u))}</b>",
        reply_markup=kb.as_markup(),
    )


@dp.callback_query(F.data.startswith("mode:"))
async def cb_mode(q: CallbackQuery):
    key = q.data.split(":", 1)[1]
    u = get_user(q.from_user.id)
    if key not in user_modes(u):
        await q.answer("У тебя нет доступа к этому режиму.", show_alert=True)
        return
    set_mode(u["id"], key)
    await q.answer(f"Режим: {MODE_TITLES[key]}")
    try:
        await q.message.edit_text(
            f"Режим переключён: <b>{MODE_TITLES[key]}</b>\n"
            f"Лимит: {fmt(MODES[key]['limit'])} токенов за 5 часов."
        )
    except Exception:
        pass


# ─────────────────────────── /limit ───────────────────────────
@dp.message(Command("limit"))
async def cmd_limit(msg: Message):
    u = get_user(r(msg).id)
    ms = user_modes(u)
    if not ms:
        await msg.answer("Режимов нет. /shop")
        return
    lines = ["<b>Лимиты 5-часового окна</b>"]
    for k in ms:
        left, secs, used = window_state(u["id"], k)
        lines.append(
            f"\n<b>{MODE_TITLES[k]}</b>\n"
            f"Использовано: {fmt(used)} из {fmt(MODES[k]['limit'])}\n"
            f"Осталось: {fmt(left)}\n"
            f"Сброс через: {human_time(secs)}"
        )
    await msg.answer("\n".join(lines))


# ─────────────────────────── /shop ───────────────────────────
@dp.message(Command("shop", "buy"))
async def cmd_shop(msg: Message):
    u = get_user(r(msg).id)
    lines = ["<b>Режимы Glyph и их стоимость</b>", ""]
    for k in MODE_ORDER:
        m = MODES[k]
        has = "уже есть" if k in user_modes(u) else "нет доступа"
        lines.append(
            f"<b>{MODE_TITLES[k]}</b>\n"
            f"Лимит: {fmt(m['limit'])} токенов / 5 ч\n"
            f"Цена: <b>{m['price']}</b>\n"
            f"Статус: {has}\n"
        )
    lines.append(
        "Оплата и выдача доступа — вручную.\n"
        f"Напиши создателю: <b>{SELLER}</b>\n"
        f'<a href="tg://resolve?domain={SELLER_USER}">Открыть чат</a>\n\n'
        "В сообщении укажи: ID, нужный режим, срок."
    )
    await msg.answer("\n".join(lines))


# ─────────────────────────── /rang ───────────────────────────
@dp.message(Command("rang", "rank"))
async def cmd_rang(msg: Message):
    if rank_of(r(msg).id) not in RANK_GRANTERS:
        await msg.answer("Ранги выдаёт только создатель.")
        return
    parts = (msg.text or "").split()
    if len(parts) < 3:
        await msg.answer(
            "<b>Выдача ранга</b>\n"
            "<code>/rang @user админ</code>\n"
            "<code>/rang 123456789 техадмин</code>\n\n"
            "Ранги: создатель, техадмин, поддержка, админ, юзер"
        )
        return
    target, err = find_user(parts[1])
    if err:
        await msg.answer(err)
        return
    new_rank = RANK_ALIASES.get(parts[2].lower())
    if not new_rank:
        await msg.answer("Такого ранга нет: создатель, техадмин, поддержка, админ, юзер.")
        return
    if target["id"] == ADMIN_ID and new_rank != R_CREATOR:
        await msg.answer("Создателя понизить нельзя.")
        return
    old = target.get("rank", R_USER)
    save_user(target["id"], rank=new_rank)
    if new_rank in MODE_GRANTERS:
        grant_mode(target["id"], "master", r(msg).id)
    await msg.answer(
        f"{target.get('nick') or target.get('username') or target['id']} — "
        f"<b>{RANK_TITLES[new_rank]}</b>\nБыло: {RANK_TITLES.get(old, old)}"
    )
    try:
        await msg.bot.send_message(target["id"],
                                   f"Твой ранг изменён: <b>{RANK_TITLES[new_rank]}</b>")
    except Exception:
        pass


# ─────────────────────────── /give_mode /take_mode ───────────────────────────
@dp.message(Command("give_mode", "givemode"))
async def cmd_give_mode(msg: Message):
    if not is_mode_granter(r(msg).id):
        await msg.answer(
            "Доступ к режимам выдают создатель и тех. админ.\n"
            f"Заявка: {SELLER}"
        )
        return
    parts = (msg.text or "").split()
    if len(parts) < 3:
        await msg.answer(
            "<b>Выдача доступа</b>\n"
            "<code>/give_mode @user free</code>\n"
            "<code>/give_mode 123456789 master</code>\n\n"
            "Режимы: free, pro, master"
        )
        return
    target, err = find_user(parts[1])
    if err:
        await msg.answer(err)
        return
    alias = {"фри": "free", "фрии": "free", "0": "free", "1": "pro",
             "про": "pro", "мастер": "master", "матeр": "master", "2": "master"}
    key = alias.get(parts[2].lower(), parts[2].lower())
    if key not in MODES:
        await msg.answer("Режимы: free, pro, master.")
        return
    if not grant_mode(target["id"], key, r(msg).id):
        await msg.answer("Уже есть доступ к этому режиму.")
        return
    await msg.answer(
        f"{target.get('nick') or target.get('username') or target['id']} — доступ к "
        f"<b>{MODE_TITLES[key]}</b> выдан.\nЛимит: {fmt(MODES[key]['limit'])} / 5 ч"
    )
    try:
        await msg.bot.send_message(
            target["id"],
            f"Тебе выдан доступ к режиму <b>{MODE_TITLES[key]}</b>\n"
            f"Лимит: {fmt(MODES[key]['limit'])} токенов за 5 часов.\n"
            "/modes — переключить."
        )
    except Exception:
        pass


@dp.message(Command("take_mode", "takemode"))
async def cmd_take_mode(msg: Message):
    if not is_mode_granter(r(msg).id):
        await msg.answer("Забирают доступ создатель и тех. админ.")
        return
    parts = (msg.text or "").split()
    if len(parts) < 2:
        await msg.answer("<code>/take_mode @user</code> — забрать все режимы,\n"
                         "<code>/take_mode @user pro</code> — только один.")
        return
    target, err = find_user(parts[1])
    if err:
        await msg.answer(err)
        return
    if target["id"] == ADMIN_ID:
        await msg.answer("У создателя режимы не отнять.")
        return
    key = None
    if len(parts) >= 3:
        key = {"про": "pro", "мастер": "master", "фри": "free"}.get(parts[2].lower(), parts[2].lower())
        if key not in MODES:
            await msg.answer("Режимы: free, pro, master.")
            return
    revoke_mode(target["id"], key)
    left = user_modes(get_user(target["id"]))
    await msg.answer(
        f"Доступ забран у {target.get('nick') or target.get('username') or target['id']}.\n"
        f"Осталось режимов: {len(left)}"
    )
    try:
        await msg.bot.send_message(target["id"], "Часть режимов ИИ закрыта. Подробнее: /shop")
    except Exception:
        pass


# ─────────────────────────── токены ───────────────────────────
@dp.message(Command("give_token"))
async def cmd_give(msg: Message):
    if rank_of(r(msg).id) not in TOKEN_TAKERS:
        await msg.answer("Начислять токены могут создатель и тех. админ.")
        return
    parts = (msg.text or "").split()
    if len(parts) < 3:
        await msg.answer("<code>/give_token @user 500000</code>")
        return
    target, err = find_user(parts[1])
    if err:
        await msg.answer(err)
        return
    try:
        amount = int(parts[2].replace(" ", ""))
    except ValueError:
        await msg.answer("Сумма должна быть числом.")
        return
    if amount <= 0:
        await msg.answer("Сумма должна быть > 0.")
        return
    with db() as c:
        c.execute("UPDATE users SET tokens = tokens + ?, updated_at=? WHERE id=?",
                  (amount, _now(), target["id"]))
    t = get_user(target["id"])
    await msg.answer(f"{t.get('nick') or '—'}: +{fmt(amount)}\nБаланс: {fmt(t['tokens'])}")


@dp.message(Command("take_token"))
async def cmd_take(msg: Message):
    if rank_of(r(msg).id) not in TOKEN_TAKERS:
        await msg.answer("Списывать токены могут создатель и тех. админ.")
        return
    parts = (msg.text or "").split()
    if len(parts) < 3:
        await msg.answer("<code>/take_token @user 100000</code>")
        return
    target, err = find_user(parts[1])
    if err:
        await msg.answer(err)
        return
    try:
        amount = int(parts[2].replace(" ", ""))
    except ValueError:
        await msg.answer("Сумма должна быть числом.")
        return
    with db() as c:
        c.execute("UPDATE users SET tokens = MAX(0, tokens - ?), updated_at=? WHERE id=?",
                  (amount, _now(), target["id"]))
    t = get_user(target["id"])
    await msg.answer(f"Списано {fmt(amount)}. Баланс: {fmt(t['tokens'])}")


# ─────────────────────────── /tab ───────────────────────────
@dp.message(Command("tab", "users"))
async def cmd_tab(msg: Message):
    if not is_staff(r(msg).id):
        await msg.answer("Только для персонала.")
        return
    c = connect_db()
    rows = c.execute(
        "SELECT u.id, u.username, u.nick, u.rank, u.tokens, "
        "(SELECT group_concat(mode) FROM user_modes m WHERE m.uid=u.id) AS modes "
        "FROM users u ORDER BY u.tokens DESC LIMIT 40"
    ).fetchall()
    total = c.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
    lines = [f"<b>Участники: {total}</b>"]
    for row in rows:
        ms = row["modes"] or "—"
        lines.append(
            f"{RANK_TITLES.get(row['rank'], row['rank'])} · <code>{row['id']}</code> · "
            f"@{row['username'] or '—'} · [{ms}] · {fmt(row['tokens'])}"
        )
    await msg.answer("\n".join(lines))


# ─────────────────────────── база: бэкап ───────────────────────────
@dp.message(Command("backup"))
async def cmd_backup(msg: Message):
    if rank_of(r(msg).id) not in (R_CREATOR, R_TECHADM):
        await msg.answer("Бэкап делает создатель и тех. админ.")
        return
    path = backup_db("manual")
    if not path:
        await msg.answer("Копия не сделалась, смотри логи.")
        return
    copies = sorted(BACKUP_DIR.glob("glyph-*.db"))
    await msg.answer(
        f"Копия сделана: <code>{path.name}</code>\n"
        f"Всего копий: {len(copies)} · период: каждые {BACKUP_HOURS:g} ч"
    )


@dp.message(Command("dbbak"))
async def cmd_dbbak(msg: Message):
    if rank_of(r(msg).id) != R_CREATOR:
        await msg.answer("Только создатель.")
        return
    from aiogram.types import FSInputFile
    path = backup_db("send")
    if not path:
        await msg.answer("Копия не сделалась.")
        return
    try:
        await msg.answer_document(
            FSInputFile(path, filename=f"glyph-backup-{datetime.now():%Y%m%d-%H%M}.db"),
            caption="Свежая база Glyph. Сохрани её вне хостинга.",
        )
    except Exception as e:
        await msg.answer(f"Не смог отправить: {e}")


# ─────────────────────────── поддержка / баги ───────────────────────────
async def create_ticket(msg: Message, body: str):
    f = r(msg)
    with db() as c:
        cur = c.execute(
            "INSERT INTO tickets (uid, text, status, created_at) VALUES (?,?,?,?)",
            (f.id, body.strip(), "open", _now()),
        )
        tid = cur.lastrowid
    await msg.answer(f"Тикет #{tid} принят. Ответят здесь же.")
    for row in connect_db().execute("SELECT id FROM users WHERE rank IN (?,?,?,?)",
                                    STAFF_VIEW).fetchall():
        try:
            await msg.bot.send_message(
                row["id"],
                f"<b>Тикет #{tid}</b> от <code>{f.id}</code> @{f.username or '—'}\n\n"
                f"{body[:1500]}\n\nОтвет: <code>/support #{tid} текст</code>",
            )
        except Exception:
            pass


@dp.message(Command("support"))
async def cmd_support(msg: Message):
    f = r(msg)
    parts = (msg.text or "").split(maxsplit=2)
    # ответ персонала: /support #1 текст
    if is_staff(f.id) and len(parts) == 3 and parts[1].startswith("#") and parts[1][1:].isdigit():
        tid = parts[1][1:]
        c = connect_db()
        row = c.execute("SELECT * FROM tickets WHERE id=?", (int(tid),)).fetchone()
        if not row:
            await msg.answer("Такого тикета нет.")
            return
        with db() as c2:
            c2.execute("UPDATE tickets SET status='answered' WHERE id=?", (int(tid),))
        try:
            await msg.bot.send_message(row["uid"], f"<b>Ответ поддержки по #{tid}</b>\n\n{parts[2]}")
            await msg.answer(f"Отправлено пользователю по #{tid}.")
        except Exception as e:
            await msg.answer(f"Не удалось отправить: {e}")
        return
    # список тикетов для персонала
    if is_staff(f.id) and len(parts) == 1:
        rows = connect_db().execute(
            "SELECT * FROM tickets ORDER BY id DESC LIMIT 20"
        ).fetchall()
        if not rows:
            await msg.answer("Тикетов нет.")
            return
        lines = ["<b>Тикеты</b>"]
        for t in rows:
            lines.append(f"#{t['id']} · <code>{t['uid']}</code> · {t['status']} · {t['text'][:60]}")
        lines.append("\nОтветить: <code>/support #1 текст</code>")
        await msg.answer("\n".join(lines))
        return
    body = parts[1].strip() if len(parts) > 1 else ""
    if not body:
        with db() as c:
            c.execute("UPDATE users SET updated_at=updated_at WHERE id=?", (f.id,))
        PENDING_SUPPORT.add(f.id)
        await msg.answer("Опиши проблему одним сообщением.")
        return
    await create_ticket(msg, body)


PENDING_SUPPORT: set[int] = set()


@dp.message(Command("delbags"))
async def cmd_bags(msg: Message):
    if not is_staff(r(msg).id):
        await msg.answer("Только для персонала.")
        return
    parts = (msg.text or "").split(maxsplit=1)
    body = parts[1].strip() if len(parts) > 1 else ""
    if body.lower() == "all":
        with db() as c:
            c.execute("DELETE FROM bugs")
        await msg.answer("Все баги удалены.")
        return
    if body.isdigit():
        with db() as c:
            cur = c.execute("DELETE FROM bugs WHERE id=?", (int(body),))
        await msg.answer("Баг удалён." if cur.rowcount else "Баг не найден.")
        return
    if body:
        with db() as c:
            cur = c.execute("INSERT INTO bugs (uid, text, created_at) VALUES (?,?,?)",
                            (r(msg).id, body, _now()))
            bid = cur.lastrowid
        await msg.answer(f"Баг #{bid} добавлен.")
        for row in connect_db().execute(
            "SELECT id FROM users WHERE rank IN (?,?)", (R_CREATOR, R_TECHADM)
        ).fetchall():
            try:
                await msg.bot.send_message(row["id"], f"<b>Баг #{bid}</b>\n{body[:1500]}")
            except Exception:
                pass
        return
    rows = connect_db().execute("SELECT * FROM bugs ORDER BY id DESC LIMIT 20").fetchall()
    if not rows:
        await msg.answer("Список багов пуст.")
        return
    lines = ["<b>Баги</b>"]
    for b in rows:
        lines.append(f"#{b['id']} · {b['text'][:80]}")
    lines.append("\nУдалить: <code>/delbags 5</code> или <code>/delbags all</code>")
    await msg.answer("\n".join(lines))


# ─────────────────────────── ИИ вкл/выкл ───────────────────────────
@dp.message(Command("assistant"))
async def cmd_assistant(msg: Message):
    save_user(r(msg).id, ai_on=1)
    await msg.answer("ИИ включён.")


@dp.message(Command("assistant_off"))
async def cmd_assistant_off(msg: Message):
    save_user(r(msg).id, ai_on=0)
    await msg.answer("ИИ выключен. Включить: /assistant")


# ─────────────────────────── основной обработчик ───────────────────────────
@dp.message(F.text)
async def on_text(msg: Message):
    f = r(msg)
    u = ensure_user(f.id, f.username or "", f.full_name or "")

    # 1) ввод тикета после /support
    if f.id in PENDING_SUPPORT and not msg.text.startswith("/"):
        PENDING_SUPPORT.discard(f.id)
        await create_ticket(msg, msg.text)
        return

    if msg.text.startswith("/"):
        return

    # 2) ИИ
    if not u.get("ai_on", True):
        await msg.answer("ИИ выключен. Включить: /assistant")
        return

    mode = current_mode(u)
    if not mode:
        await msg.answer(
            "У тебя нет доступа ни к одному режиму.\n\n"
            f"Напиши {SELLER} — доступ выдаётся по заявке.\nПодробнее: /shop"
        )
        return

    left, secs, used = window_state(f.id, mode)
    if left <= 0:
        await msg.answer(
            f"Лимит <b>{MODE_TITLES[mode]}</b> исчерпан ({fmt(MODES[mode]['limit'])} за 5 ч).\n"
            f"Сброс через {human_time(secs)}.\n"
            f"Другой режим: /modes · Больше — {SELLER}"
        )
        return

    await msg.bot.send_chat_action(msg.chat.id, ChatAction.TYPING)

    # история берётся из БД — переживает рестарт
    hist = u.get("history") or []
    hist.append({"role": "user", "content": msg.text})
    hist = hist[-HISTORY_LEN * 2:]
    messages = [{"role": "system", "content": MODE_PROMPT[mode]}, *hist]

    try:
        answer, spent = await ask_klinch(messages, MODES[mode]["max_out"])
    except Exception as e:
        log.exception("Klinch")
        await msg.answer(f"Сбой запроса: {e}")
        return

    push_history(f.id, "user", msg.text)
    push_history(f.id, "assistant", answer)
    add_usage(f.id, mode, spent)

    left_new, secs2, _ = window_state(f.id, mode)
    for i in range(0, len(answer), 4000):
        await msg.answer(answer[i:i + 4000])
    await msg.answer(
        f"<i>{MODE_TITLES[mode]} · −{fmt(spent)} · осталось {fmt(left_new)} "
        f"до сброса через {human_time(secs2)}</i>"
    )


@dp.message(F.text.startswith("/"))
async def unknown_command(msg: Message):
    cmd = (msg.text or "").split()[0]
    await msg.answer(f"Команда <code>{cmd}</code> не найдена.\nВсе команды: /help или /cmd")


# ─────────────────────────── запуск ───────────────────────────
async def main():
    connect_db()
    # создатель
    ensure_user(ADMIN_ID, ADMIN_USER, ADMIN_NICK)
    for m in MODE_ORDER:
        grant_mode(ADMIN_ID, m, ADMIN_ID)

    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    me = await bot.get_me()
    log.info("Запущен @%s (id %s). Создатель: %s id %s", me.username, me.id, ADMIN_NICK, ADMIN_ID)

    tasks = [asyncio.create_task(backup_loop())]
    try:
        await bot.set_my_commands([
            BotCommand(command="start", description="Регистрация"),
            BotCommand(command="help", description="Все команды"),
            BotCommand(command="modes", description="Режимы ИИ"),
            BotCommand(command="limit", description="Остаток лимита"),
            BotCommand(command="shop", description="Доступ к режимам"),
            BotCommand(command="profile", description="Профиль"),
            BotCommand(command="support", description="Поддержка"),
            BotCommand(command="assistant", description="Включить ИИ"),
            BotCommand(command="assistant_off", description="Выключить ИИ"),
        ])
        await dp.start_polling(bot, allowed_updates=["message", "callback_query"])
    finally:
        for t in tasks:
            t.cancel()
        backup_db("shutdown")
        if SESSION and not SESSION.closed:
            await SESSION.close()
        if _conn is not None:
            _conn.close()


if __name__ == "__main__":
    asyncio.run(main())

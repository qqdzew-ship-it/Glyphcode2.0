# glyph.py — Glyph bot v2 (single-file, aiogram 3.15)
# pip install aiogram==3.15.0 aiohttp python-dotenv

import os
import json
import asyncio
import logging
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
    Message, CallbackQuery, InlineKeyboardMarkup,
    InlineKeyboardButton, BotCommand,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

# ─────────────── настройки ───────────────
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
if not BOT_TOKEN:
    raise SystemExit("BOT_TOKEN не задан в переменных окружения")

KLINCH_KEY   = os.getenv("KLINCH_KEY", "")
KLINCH_URL   = os.getenv("KLINCH_URL", "https://klinch.cloud/v1/chat/completions")
KLINCH_MODEL = os.getenv("KLINCH_MODEL", "claude-haiku-4-5")
MAX_TOKENS   = int(os.getenv("MAX_TOKENS", "220"))
HISTORY_LEN  = int(os.getenv("HISTORY", "4"))
START_BAL    = int(os.getenv("START_BAL", "5000"))
STATE_PATH   = Path(os.getenv("STATE_PATH", "state.json"))

ADMIN_ID   = int(os.getenv("ADMIN_ID", "7347711267"))
ADMIN_USER = os.getenv("ADMIN_USER", "Linkedzew").lstrip("@")
ADMIN_NICK = os.getenv("ADMIN_NICK", "Dzewio")

SELLER       = os.getenv("SELLER", "@" + ADMIN_USER)
SBER_PHONE   = os.getenv("SBER_PHONE", "89315654178")
SBER_NAME    = os.getenv("SBER_NAME", "Сбербанк")
RUB_PER_TOKEN = 0.0001            # 100 ₽ за 1 000 000
MIN_BUY       = 1_000_000

# ⚠️ Безопасность: ключ обязателен. Без него бот не стартует.
assert KLINCH_KEY, "KLINCH_KEY не задан в переменных окружения"

SYSTEM_PROMPT = (
    "Ты Glyph — ИИ-ассистент в Telegram. Отвечай по делу, коротко и грамотно "
    "на языке собеседника. Ты никогда не называешь себя какой-либо сторонней "
    "моделью или компанией-разработчиком. Твой создатель — Dzewio (@Linkedzew)."
)

# ─────────────── состояние ───────────────
def default_state() -> dict:
    return {"users": {}, "promos": {}, "tickets": {}, "bugs": [], "seq": {"ticket": 0, "bug": 0}}

def load_state() -> dict:
    st = default_state()
    if STATE_PATH.exists():
        try:
            data = json.loads(STATE_PATH.read_text("utf-8"))
            for k in st:
                if k in data:
                    st[k] = data[k]
        except Exception:
            logging.exception("state.json повреждён, стартую с чистого")
    return st

STATE = load_state()

def save_state() -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(STATE, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(STATE_PATH)

def next_id(kind: str) -> int:
    STATE["seq"][kind] = STATE["seq"].get(kind, 0) + 1
    return STATE["seq"][kind]

# ─────────────── ранги ───────────────
R_CREATOR, R_SUPPORT, R_ADMIN, R_USER = "creator", "support", "admin", "user"
RANK_ALIASES = {
    "создатель": R_CREATOR, "создательница": R_CREATOR, "владелец": R_CREATOR,
    "owner": R_CREATOR, "creator": R_CREATOR,
    "поддержка": R_SUPPORT, "саппорт": R_SUPPORT, "support": R_SUPPORT,
    "админ": R_ADMIN, "admin": R_ADMIN, "помощник": R_ADMIN,
    "юзер": R_USER, "user": R_USER, "пользователь": R_USER, "обычный": R_USER,
}
RANK_TITLES = {R_CREATOR: "Создатель", R_SUPPORT: "Поддержка", R_ADMIN: "Админ", R_USER: "Пользователь"}

def ensure_user(uid: int) -> dict:
    u = STATE["users"].get(str(uid))
    if u is None:
        u = {"id": uid, "username": "", "nick": "", "rank": R_USER,
             "tokens": START_BAL, "authorized": False, "ai_on": True,
             "history": [], "created": datetime.now().isoformat(timespec="seconds")}
        STATE["users"][str(uid)] = u
    if uid == ADMIN_ID:
        u["rank"] = R_CREATOR
    return u

def rank_of(uid: int) -> str:
    u = STATE["users"].get(str(uid))
    return u["rank"] if u else (R_CREATOR if uid == ADMIN_ID else R_USER)

def is_creator(uid: int) -> bool:
    return rank_of(uid) == R_CREATOR

def is_staff(uid: int) -> bool:
    return rank_of(uid) in (R_CREATOR, R_SUPPORT, R_ADMIN)

def find_user(text: str):
    t = (text or "").strip()
    if not t:
        return None, "пустой аргумент"
    if t.isdigit() or (t.startswith("-") and t[1:].isdigit()):
        u = STATE["users"].get(t)
        return (u, None) if u else (None, "Пользователь с таким ID не найден")
    key = t.lstrip("@").lower()
    for u in STATE["users"].values():
        if key and key in (u.get("username", "").lower(), u.get("nick", "").lower()):
            return u, None
    return None, "Пользователь не найден — пусть сначала напишет боту /start"

def fmt(n: int) -> str:
    return f"{n:,}".replace(",", " ")

def ruble(tokens: int) -> str:
    return f"{tokens * RUB_PER_TOKEN:,.2f}".replace(",", " ").replace(".", ",") + " ₽"

# ─────────────── бот ───────────────
dp = Dispatcher()

def kb(rows) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for row in rows:
        b.row(*[InlineKeyboardButton(text=t, callback_data=d) for t, d in row])
    return b.as_markup()

HELP_TEXT = (
    "<b>Glyph — команды</b>\n\n"
    "<b>Общение</b>\n"
    "/start — регистрация и профиль\n"
    "/profile — профиль и баланс\n"
    "/assistant — включить ИИ\n"
    "/assistant_off — выключить ИИ\n"
    "/reset — очистить контекст\n"
    "/cancel — отменить ввод\n\n"
    "<b>Токены</b>\n"
    "/shop — купить токены (от 1 млн)\n"
    "/promo КОД — активировать промокод\n\n"
    "<b>Поддержка</b>\n"
    "/support — написать проблему\n"
    "/mytickets — мои обращения\n\n"
    "<b>Персонал</b>\n"
    "/bags — список багов\n"
    "/bug текст — записать баг\n"
    "/delbags N|all — удалить баг\n"
    "/give_token @user N — начислить\n"
    "/take_token @user N — списать\n"
    "/tab — участники\n"
    "/rang @user ранг — выдать ранг (создатель)\n"
    "/promo create КОД ТОКЕНЫ ЛИМИТ — создать промокод (создатель)\n"
    "/promo delete КОД — удалить промокод (создатель)\n"
    "/promo list — промокоды (создатель)\n\n"
    f"Оплата и вопросы: {SELLER}"
)

def shop_kb() -> InlineKeyboardMarkup:
    packs = [(1_000_000, "1 млн"), (5_000_000, "5 млн"),
             (10_000_000, "10 млн"), (25_000_000, "25 млн")]
    rows = [[(f"{label} — {ruble(a)}", f"buy:{a}")] for a, label in packs]
    rows.append([("Своя сумма", "buy_custom")])
    return kb(rows)

# ─────────────── /start ───────────────
@dp.message(CommandStart())
async def cmd_start(msg: Message):
    u = ensure_user(msg.from_user.id)
    u["username"] = (msg.from_user.username or "").lower()
    u["nick"] = msg.from_user.full_name
    first = not u["authorized"]
    u["authorized"] = True
    save_state()
    await msg.answer(
        (f"Привет, <b>{u['nick']}</b>! Регистрация пройдена.\n\n" if first
         else f"С возвращением, <b>{u['nick']}</b>.\n\n")
        + f"Ранг: <b>{RANK_TITLES[rank_of(u['id'])]}</b>\n"
          f"Токенов: <b>{fmt(u['tokens'])}</b>\n\n"
          f"Пиши вопрос — отвечу. Все команды: /help"
    )

@dp.message(Command("help", "cmd"))
async def cmd_help(msg: Message):
    await msg.answer(HELP_TEXT)

@dp.message(Command("profile", "me", "whoami"))
async def cmd_profile(msg: Message):
    u = ensure_user(msg.from_user.id)
    await msg.answer(
        f"<b>Профиль</b>\n"
        f"Ник: {u['nick'] or '—'}\n"
        f"Юзернейм: @{u['username'] or '—'}\n"
        f"ID: <code>{u['id']}</code>\n"
        f"Ранг: <b>{RANK_TITLES[rank_of(u['id'])]}</b>\n"
        f"Токенов: <b>{fmt(u['tokens'])}</b>\n"
        f"ИИ: {'включён' if u.get('ai_on', True) else 'выключен'}"
    )

@dp.message(Command("assistant"))
async def cmd_ai_on(msg: Message):
    ensure_user(msg.from_user.id)["ai_on"] = True
    save_state()
    await msg.answer("ИИ включён. Пиши вопрос.")

@dp.message(Command("assistant_off"))
async def cmd_ai_off(msg: Message):
    ensure_user(msg.from_user.id)["ai_on"] = False
    save_state()
    await msg.answer("ИИ выключен. Включить: /assistant")

@dp.message(Command("reset"))
async def cmd_reset(msg: Message):
    ensure_user(msg.from_user.id)["history"] = []
    save_state()
    await msg.answer("Контекст очищен.")

@dp.message(Command("cancel"))
async def cmd_cancel(msg: Message):
    u = ensure_user(msg.from_user.id)
    u.pop("await_support", None)
    u.pop("await_amount", None)
    save_state()
    await msg.answer("Отменено.")

# ─────────────── ИИ ───────────────
async def ask_klinch(messages: list) -> tuple[str, int]:
    """Возвращает (текст, total_tokens из usage Klinch)."""
    headers = {"Authorization": f"Bearer {KLINCH_KEY}", "Content-Type": "application/json"}
    payload = {"model": KLINCH_MODEL, "max_tokens": MAX_TOKENS, "messages": messages}
    timeout = aiohttp.ClientTimeout(total=120)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.post(KLINCH_URL, headers=headers, json=payload) as r:
            if r.status == 402:
                raise RuntimeError("баланс Klinch закончился — напиши создателю")
            body = await r.text()
            if r.status != 200:
                raise RuntimeError(f"API {r.status}: {body[:250]}")
            data = await r.json()
            content = data["choices"][0]["message"]["content"].strip()
            spent = (data.get("usage") or {}).get("total_tokens") or (len(content) // 4)
            return content, spent

# ─────────────── магазин ───────────────
@dp.message(Command("shop", "buy"))
async def cmd_shop(msg: Message):
    await msg.answer(
        "<b>Магазин токенов</b>\n"
        f"1 000 000 токенов — <b>{ruble(1_000_000)}</b>\n"
        f"Минимальная покупка — {fmt(MIN_BUY)} токенов.\n\n"
        "Выбери пакет или введи свою сумму.",
        reply_markup=shop_kb(),
    )

@dp.callback_query(F.data.startswith("buy:"))
async def cb_buy(cb: CallbackQuery):
    amount = int(cb.data.split(":")[1])
    await send_invoice(cb.message, cb.from_user.id, amount)
    await cb.answer()

@dp.callback_query(F.data == "buy_custom")
async def cb_buy_custom(cb: CallbackQuery):
    u = ensure_user(cb.from_user.id)
    u["await_amount"] = True
    save_state()
    await cb.message.answer(
        f"Введи количество токенов числом, от {fmt(MIN_BUY)}:\n"
        "<i>например: 2500000</i>\nОтмена: /cancel"
    )
    await cb.answer()

async def send_invoice(target: Message, uid: int, amount: int):
    await target.answer(
        f"<b>Счёт на оплату</b>\n\n"
        f"Токенов: <b>{fmt(amount)}</b>\n"
        f"К оплате: <b>{ruble(amount)}</b>\n\n"
        f"Перевод на Сбер:\n"
        f"<code>{SBER_PHONE}</code> — {SBER_NAME}\n"
        f"Получатель: {ADMIN_NICK}\n\n"
        f"Комментарий к переводу обязателен:\n"
        f"<code>GLYPH {uid}</code>\n\n"
        f"После перевода нажми «Я оплатил».",
        reply_markup=kb([[("Я оплатил", f"paid:{amount}")], [("Отмена", "cancel")]]),
    )

@dp.callback_query(F.data == "cancel")
async def cb_cancel(cb: CallbackQuery):
    await cb.message.edit_reply_markup(reply_markup=None)
    await cb.message.answer("Отменено.")
    await cb.answer()

@dp.callback_query(F.data.startswith("paid:"))
async def cb_paid(cb: CallbackQuery):
    amount = int(cb.data.split(":")[1])
    u = ensure_user(cb.from_user.id)
    tid = next_id("ticket")
    STATE["tickets"][str(tid)] = {
        "id": tid, "uid": u["id"],
        "user": f"{u['nick']} @{u['username'] or '—'}",
        "kind": "payment", "amount": amount, "rub": ruble(amount),
        "text": "Заявка на пополнение после перевода на Сбер",
        "status": "open", "created": datetime.now().isoformat(timespec="seconds"),
    }
    save_state()
    await cb.message.edit_reply_markup(reply_markup=None)
    await cb.message.answer(
        f"Заявка #{tid} отправлена создателю.\n"
        f"Токены начислят после проверки перевода."
    )
    note = (
        f"<b>Заявка на оплату #{tid}</b>\n"
        f"{u['nick']} @{u['username'] or '—'} <code>{u['id']}</code>\n"
        f"Пакет: {fmt(amount)} ток. — {ruble(amount)}\n"
        f"Проверь перевод на {SBER_PHONE}.\n\n"
        f"Начислить: <code>/give_token {u['id']} {amount}</code>"
    )
    for staff in STATE["users"].values():
        if staff.get("rank") in (R_CREATOR, R_ADMIN) and staff["id"] != u["id"]:
            try:
                await cb.bot.send_message(staff["id"], note)
            except Exception:
                continue
    await cb.answer()

# ─────────────── промокоды ───────────────
@dp.message(Command("promo"))
async def cmd_promo(msg: Message):
    parts = (msg.text or "").split()
    uid = msg.from_user.id
    ensure_user(uid)

    if len(parts) == 1:
        await msg.answer(
            "<b>Промокоды</b>\nАктивировать: <code>/promo КОД</code>"
            + ("\nСоздать: <code>/promo create КОД ТОКЕНЫ ЛИМИТ</code>"
               "\nУдалить: <code>/promo delete КОД</code>"
               "\nСписок: <code>/promo list</code>" if is_creator(uid) else "")
        )
        return

    sub = parts[1].lower()

    if sub == "create":
        if not is_creator(uid):
            await msg.answer("Только создатель создаёт промокоды.")
            return
        if len(parts) < 4:
            await msg.answer("Формат: <code>/promo create КОД ТОКЕНЫ [ЛИМИТ]</code>")
            return
        code = parts[2].upper()
        try:
            tokens = int(parts[3])
            limit = int(parts[4]) if len(parts) > 4 else 1
        except ValueError:
            await msg.answer("Токены и лимит — числа.")
            return
        if code in STATE["promos"]:
            await msg.answer("Такой промокод уже есть.")
            return
        STATE["promos"][code] = {"tokens": tokens, "limit": limit, "used_by": []}
        save_state()
        await msg.answer(f"Промокод <code>{code}</code> создан: {fmt(tokens)} ток., {limit} активаций.")
        return

    if sub == "delete":
        if not is_creator(uid):
            await msg.answer("Только создатель удаляет промокоды.")
            return
        code = parts[2].upper() if len(parts) > 2 else ""
        if not code:
            await msg.answer("Формат: <code>/promo delete КОД</code>")
            return
        if STATE["promos"].pop(code, None) is None:
            await msg.answer("Такого промокода нет.")
            return
        save_state()
        await msg.answer(f"Промокод <code>{code}</code> удалён.")
        return

    if sub == "list":
        if not is_creator(uid):
            await msg.answer("Список промокодов видит только создатель.")
            return
        if not STATE["promos"]:
            await msg.answer("Промокодов нет.")
            return
        lines = ["<b>Промокоды</b>"] + [
            f"<code>{c}</code> — {fmt(p['tokens'])} ток., {len(p['used_by'])}/{p['limit']}"
            for c, p in STATE["promos"].items()
        ]
        await msg.answer("\n".join(lines))
        return

    code = parts[1].upper()
    p = STATE["promos"].get(code)
    if not p:
        await msg.answer("Промокод не найден. Проверь код или смотри /help.")
        return
    if uid in p["used_by"]:
        await msg.answer("Ты уже использовал этот промокод.")
        return
    if len(p["used_by"]) >= p["limit"]:
        await msg.answer("Лимит активаций исчерпан.")
        return
    p["used_by"].append(uid)
    u = ensure_user(uid)
    u["tokens"] += p["tokens"]
    save_state()
    await msg.answer(
        f"Промокод <code>{code}</code> активирован.\n"
        f"+{fmt(p['tokens'])} токенов\nБаланс: <b>{fmt(u['tokens'])}</b>"
    )

# ─────────────── поддержка ───────────────
@dp.message(Command("support", "report"))
async def cmd_support(msg: Message):
    u = ensure_user(msg.from_user.id)
    parts = (msg.text or "").split(maxsplit=1)
    if len(parts) == 2 and parts[1].strip():
        await create_ticket(msg, u, parts[1].strip())
        return
    u["await_support"] = True
    save_state()
    await msg.answer("Опиши проблему одним сообщением — оно уйдёт поддержке. Отмена: /cancel")

async def create_ticket(msg: Message, u: dict, text: str):
    tid = next_id("ticket")
    STATE["tickets"][str(tid)] = {
        "id": tid, "uid": u["id"],
        "user": f"{u['nick']} @{u['username'] or '—'}",
        "kind": "support", "text": text, "status": "open",
        "created": datetime.now().isoformat(timespec="seconds"),
    }
    save_state()
    await msg.answer(f"Обращение #{tid} отправлено поддержке. Ответ придёт сюда.")
    card = (f"<b>Обращение #{tid}</b>\n"
            f"{u['nick']} @{u['username'] or '—'} <code>{u['id']}</code>\n\n{text}")
    markup = kb([[("Ответить", f"tp_reply:{tid}"), ("Закрыть", f"tp_close:{tid}")]])
    sent = 0
    for staff in STATE["users"].values():
        if staff.get("rank") in (R_CREATOR, R_SUPPORT) and staff["id"] != u["id"]:
            try:
                await msg.bot.send_message(staff["id"], card, reply_markup=markup)
                sent += 1
            except Exception:
                continue
    if not sent:
        try:
            await msg.bot.send_message(ADMIN_ID, card, reply_markup=markup)
        except Exception:
            logging.warning("некому отправить тикет %s", tid)

@dp.message(Command("mytickets"))
async def cmd_my_tickets(msg: Message):
    uid = msg.from_user.id
    mine = [t for t in STATE["tickets"].values() if t["uid"] == uid]
    if not mine:
        await msg.answer("Обращений нет. Написать: /support")
        return
    marks = {"open": "[ждёт]", "answered": "[ответ]", "closed": "[закрыто]"}
    lines = ["<b>Мои обращения</b>"] + [
        f"{marks.get(t['status'], '')} #{t['id']} — {t['text'][:60]}"
        for t in sorted(mine, key=lambda x: x["id"], reverse=True)[:10]
    ]
    await msg.answer("\n".join(lines))

@dp.callback_query(F.data.startswith("tp_"))
async def cb_ticket(cb: CallbackQuery):
    action, _, tid = cb.data.partition(":")
    if not is_staff(cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    t = STATE["tickets"].get(tid)
    if not t:
        await cb.answer("Обращение не найдено", show_alert=True)
        return
    if action == "tp_close":
        t["status"] = "closed"
        save_state()
        await cb.message.edit_reply_markup(reply_markup=None)
        await cb.message.answer(f"Обращение #{tid} закрыто.")
        try:
            await cb.bot.send_message(t["uid"], f"Обращение #{tid} закрыто поддержкой.")
        except Exception:
            pass
        await cb.answer()
        return
    STATE.setdefault("await_reply", {})[str(cb.from_user.id)] = int(tid)
    save_state()
    await cb.message.answer(f"Напиши ответ на обращение #{tid} одним сообщением. Отмена: /cancel")
    await cb.answer()

# ─────────────── баги ───────────────
@dp.message(Command("bug"))
async def cmd_bug(msg: Message):
    if not is_staff(msg.from_user.id):
        await msg.answer("Команда только для персонала.")
        return
    parts = (msg.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await msg.answer("Формат: <code>/bug описание</code>")
        return
    bid = next_id("bug")
    STATE["bugs"].append({"id": bid, "text": parts[1].strip(),
                          "author": msg.from_user.id, "status": "open"})
    save_state()
    await msg.answer(f"Баг #{bid} записан. Закрыть: /delbags {bid}")

@dp.message(Command("bags"))
async def cmd_bags(msg: Message):
    if not is_staff(msg.from_user.id):
        await msg.answer("Команда только для персонала.")
        return
    if not STATE["bugs"]:
        await msg.answer("Список багов пуст.")
        return
    lines = ["<b>Баги</b>"] + [f"#{b['id']} — {b['text']}" for b in STATE["bugs"]]
    await msg.answer("\n".join(lines))

@dp.message(Command("delbags"))
async def cmd_delbags(msg: Message):
    if rank_of(msg.from_user.id) not in (R_CREATOR, R_SUPPORT):
        await msg.answer("Удалять баги может создатель или поддержка.")
        return
    parts = (msg.text or "").split()
    tgt = parts[1] if len(parts) > 1 else ""
    if not tgt:
        await msg.answer("Формат: <code>/delbags 5</code> или <code>/delbags all</code>")
        return
    if tgt.lower() == "all":
        if not STATE["bugs"]:
            await msg.answer("Список багов пуст.")
            return
        STATE["bugs"] = []
        save_state()
        await msg.answer("Все баги удалены.")
        return
    if not tgt.isdigit():
        await msg.answer("Формат: <code>/delbags 5</code> или <code>/delbags all</code>")
        return
    before = len(STATE["bugs"])
    STATE["bugs"] = [b for b in STATE["bugs"] if b["id"] != int(tgt)]
    save_state()
    await msg.answer("Баг удалён." if len(STATE["bugs"]) < before else "Баг не найден.")

# ─────────────── персонал: ранги, токены, таблица ───────────────
@dp.message(Command("rang", "rank"))
async def cmd_rang(msg: Message):
    if not is_creator(msg.from_user.id):
        await msg.answer("Выдавать ранги может только создатель.")
        return
    parts = (msg.text or "").split()
    if len(parts) < 3:
        await msg.answer(
            "<b>Выдача ранга</b>\n"
            "Формат: <code>/rang @username админ</code>\n"
            "или: <code>/rang 123456789 поддержка</code>\n\n"
            "Ранги: создатель, поддержка, админ, юзер"
        )
        return
    target, err = find_user(parts[1])
    if err:
        await msg.answer(err)
        return
    new_rank = RANK_ALIASES.get(parts[2].lower())
    if not new_rank:
        await msg.answer("Такого ранга нет: создатель, поддержка, админ, юзер.")
        return
    if target["id"] == ADMIN_ID and new_rank != R_CREATOR:
        await msg.answer("Создателя понизить нельзя.")
        return
    old = target.get("rank", R_USER)
    target["rank"] = new_rank
    save_state()
    await msg.answer(
        f"{target['nick'] or target['username']} — <b>{RANK_TITLES[new_rank]}</b> "
        f"(было: {RANK_TITLES[old]})"
    )
    try:
        await msg.bot.send_message(target["id"], f"Твой ранг изменён: <b>{RANK_TITLES[new_rank]}</b>")
    except Exception:
        pass

@dp.message(Command("give_token"))
async def cmd_give(msg: Message):
    if not is_staff(msg.from_user.id):
        await msg.answer("Только для персонала.")
        return
    parts = (msg.text or "").split()
    if len(parts) < 3:
        await msg.answer("Формат: <code>/give_token @user 1000000</code>")
        return
    target, err = find_user(parts[1])
    if err:
        await msg.answer(err)
        return
    try:
        amount = int(parts[2].replace(" ", ""))
    except ValueError:
        await msg.answer("Сумма — число.")
        return
    if amount <= 0:
        await msg.answer("Сумма должна быть больше нуля.")
        return
    target["tokens"] = target.get("tokens", 0) + amount
    save_state()
    await msg.answer(f"{target['nick'] or target['username']}: +{fmt(amount)}\nБаланс: {fmt(target['tokens'])}")
    try:
        await msg.bot.send_message(target["id"], f"Начислено {fmt(amount)} токенов.\nБаланс: {fmt(target['tokens'])}")
    except Exception:
        pass

@dp.message(Command("take_token"))
async def cmd_take(msg: Message):
    if rank_of(msg.from_user.id) not in (R_CREATOR, R_ADMIN):
        await msg.answer("Списывать может создатель или админ.")
        return
    parts = (msg.text or "").split()
    if len(parts) < 3:
        await msg.answer("Формат: <code>/take_token @user 1000000</code>")
        return
    target, err = find_user(parts[1])
    if err:
        await msg.answer(err)
        return
    try:
        amount = int(parts[2].replace(" ", ""))
    except ValueError:
        await msg.answer("Сумма — число.")
        return
    target["tokens"] = max(0, target.get("tokens", 0) - amount)
    save_state()
    await msg.answer(f"Списано {fmt(amount)}. Баланс: {fmt(target['tokens'])}")

@dp.message(Command("tab", "users"))
async def cmd_tab(msg: Message):
    if not is_staff(msg.from_user.id):
        await msg.answer("Только для персонала.")
        return
    users = sorted(STATE["users"].values(), key=lambda x: x.get("tokens", 0), reverse=True)
    lines = [f"<b>Участники: {len(users)}</b>"]
    for u in users[:30]:
        lines.append(
            f"{RANK_TITLES[u.get('rank', R_USER)]} · <code>{u['id']}</code> · "
            f"@{u.get('username') or '—'} · {fmt(u.get('tokens', 0))}"
        )
    await msg.answer("\n".join(lines))

# ─────────────── единый обработчик текста ───────────────
@dp.message(F.text)
async def on_text(msg: Message):
    uid = msg.from_user.id
    u = ensure_user(uid)

    if msg.from_user.username and u["username"] != (msg.from_user.username or "").lower():
        u["username"] = (msg.from_user.username or "").lower()
        save_state()

    # 1. ответ персонала в тикет
    pending = STATE.get("await_reply", {}).pop(str(uid), None)
    if pending:
        save_state()
        t = STATE["tickets"].get(str(pending))
        if t and is_staff(uid):
            t["status"] = "answered"
            save_state()
            try:
                await msg.bot.send_message(t["uid"], f"<b>Ответ поддержки по #{pending}</b>\n\n{msg.text}")
                await msg.answer(f"Ответ отправлен пользователю по #{pending}.")
            except Exception as e:
                await msg.answer(f"Не удалось отправить: {e}")
            return

    # 2. ввод обращения в поддержку
    if u.pop("await_support", False):
        save_state()
        await create_ticket(msg, u, msg.text.strip())
        return

    # 3. ввод своей суммы токенов
    if u.pop("await_amount", False):
        save_state()
        raw = "".join(ch for ch in msg.text if ch.isdigit())
        if not raw:
            await msg.answer("Нужно число, например 2500000. Попробуй снова /shop.")
            return
        amount = int(raw)
        if amount < MIN_BUY:
            await msg.answer(f"Минимум {fmt(MIN_BUY)} токенов ({ruble(MIN_BUY)}). Попробуй снова /shop.")
            return
        await send_invoice(msg, uid, amount)
        return

    # 4. обычный диалог с ИИ
    if msg.text.startswith("/"):
        return  # неизвестные команды ловит нижний хендлер

    if not u.get("ai_on", True):
        await msg.answer("ИИ выключен. Включить: /assistant")
        return
    if u["tokens"] <= 0:
        await msg.answer(f"Токены закончились. Купить: /shop\nПродавец: {SELLER}")
        return

    await msg.bot.send_chat_action(msg.chat.id, ChatAction.TYPING)
    hist = u.setdefault("history", [])
    hist.append({"role": "user", "content": msg.text})
    hist[:] = hist[-HISTORY_LEN * 2:]
    try:
        answer, spent = await ask_klinch([{"role": "system", "content": SYSTEM_PROMPT}, *hist])
    except Exception as e:
        await msg.answer(f"Сбой запроса: {e}")
        return

    u["tokens"] = max(0, u["tokens"] - spent)
    hist.append({"role": "assistant", "content": answer})
    hist[:] = hist[-HISTORY_LEN * 2:]
    save_state()

    for i in range(0, len(answer), 4000):
        await msg.answer(answer[i:i + 4000])
    await msg.answer(f"<i>Списано {spent} ток. Остаток: {fmt(u['tokens'])}</i>")

@dp.message(F.text.startswith("/"))
async def unknown_command(msg: Message):
    cmd = (msg.text or "").split()[0]
    await msg.answer(f"Команда <code>{cmd}</code> не найдена.\nВсе команды: /help или /cmd")

# ─────────────── запуск ───────────────
async def main():
    logging.basicConfig(level=logging.INFO)
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    me = await bot.get_me()
    print(f"Запущен @{me.username} (id {me.id}). Создатель: {ADMIN_NICK} id {ADMIN_ID}")
    ensure_user(ADMIN_ID)
    save_state()
    await bot.set_my_commands([
        BotCommand(command="start", description="Регистрация"),
        BotCommand(command="help", description="Все команды"),
        BotCommand(command="profile", description="Мой профиль"),
        BotCommand(command="shop", description="Купить токены"),
        BotCommand(command="promo", description="Промокод"),
        BotCommand(command="support", description="Написать в поддержку"),
        BotCommand(command="assistant", description="Включить ИИ"),
        BotCommand(command="assistant_off", description="Выключить ИИ"),
    ])
    await dp.start_polling(bot, allowed_updates=["message", "callback_query"])

if __name__ == "__main__":
    asyncio.run(main())

"""Заявки на доступ: незнакомец пишет боту /otp → в чат мониторинга приходит
карточка «Разрешить / Запретить». «Разрешить» заводит гостя (ops/add-guest.sh:
unix-пользователь g_<ник>, своя папка, ACL), кладёт ему токен подписки и сразу
присылает код входа в веб. Решения — в data/access_requests.json.
"""

import asyncio
import html
import json
import re
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Dict

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from config.settings import settings
from src.bot import users
from src.ops import monitor
from src.utils.logger import setup_logger

logger = setup_logger(__name__)

_PATH = Path(settings.data_dir) / "access_requests.json"
_SCRIPT = Path(__file__).resolve().parents[2] / "ops" / "add-guest.sh"


def _load() -> Dict[str, Dict[str, Any]]:
    try:
        return json.loads(_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _save(data) -> None:
    _PATH.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def _find(user_id: int):
    for rid, r in _load().items():
        if r["user_id"] == user_id:
            return rid, r
    return None, None


async def unknown_otp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Любое сообщение в личку от того, кого бот не знает (/otp, /start, «Привет»)."""
    u = update.effective_user
    rid, req = _find(u.id)
    if req and req["status"] == "denied":
        await update.message.reply_text("Владелец бота отклонил запрос на доступ.")
        return
    if req and req["status"] == "pending":
        await update.message.reply_text("Запрос уже у владельца — напишу, как только ответит.")
        return
    if req and req["status"] == "approved":  # одобрен, но профиль не нашёлся (сменил ник?) — пусть разберётся владелец
        await monitor.notify(f"⚠️ Одобренный {_who(req)} пишет боту, но его профиль не найден.",
                             key=f"lost:{u.id}", cooldown=3600, parse_mode="HTML")
        await update.message.reply_text("Что-то сломалось с доступом — уже сообщил владельцу.")
        return
    if monitor.chat_id() is None:
        await update.message.reply_text("Это личный бот, доступ к нему сейчас не выдаётся.")
        return
    rid = uuid.uuid4().hex[:10]
    data = _load()
    data[rid] = {"user_id": u.id, "username": u.username, "name": u.full_name,
                 "chat_id": update.effective_chat.id, "status": "pending", "asked": time.time(),
                 "first_message": (update.message.text or "")[:200]}
    _save(data)
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Разрешить", callback_data=f"acc_ok_{rid}"),
        InlineKeyboardButton("🚫 Запретить", callback_data=f"acc_no_{rid}"),
    ]])
    lang = f", язык {html.escape(u.language_code)}" if u.language_code else ""
    said = f"\nНаписал(а): «{html.escape(data[rid]['first_message'])}»" if data[rid]["first_message"] else ""
    await monitor.notify(f"🙋 Просит доступ к Claude: {_who(data[rid])}, id {u.id}{lang}{said}",
                         reply_markup=keyboard, parse_mode="HTML")
    await update.message.reply_text(
        "Здравствуйте! Это личный бот с Claude — помощником, который отвечает на вопросы, "
        "помогает с текстами, файлами и напоминаниями.\n\nОтправил запрос владельцу бота — "
        "напишу сюда, как только он ответит.")
    logger.info(f"Access request from {u.username or '-'} ({u.id})")


def _who(req) -> str:
    """Имя со ссылкой на профиль (ссылка работает и без ника) — HTML."""
    name = html.escape(req.get("name") or "без имени")
    nick = f" (@{html.escape(req['username'])})" if req.get("username") else " (без ника)"
    return f'<a href="tg://user?id={int(req["user_id"])}">{name}</a>{nick}'


_TRANSLIT = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                     ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p",
                      "r", "s", "t", "u", "f", "h", "ts", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya"]))


def _unix_name(req) -> str:
    """Первое свободное в системе имя g_<ник>; без ника — g_<имя латиницей>, иначе g_u<id>."""
    src = req.get("username") or "".join(_TRANSLIT.get(c, c) for c in (req.get("name") or "").lower())
    slug = re.sub(r"[^a-z0-9_]", "", src.lower())[:20] or f"u{req['user_id']}"
    base = "g_" + slug
    name, n = base, 1
    while subprocess.run(["id", name], capture_output=True).returncode == 0:
        n += 1
        name = f"{base}{n}"
    return name


async def decision(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not users.is_owner(q.from_user.username):
        await q.answer("Решает только владелец.", show_alert=True)
        return
    _, verdict, rid = q.data.split("_", 2)
    data = _load()
    req = data.get(rid)
    if req is None or req["status"] != "pending":
        await q.answer("Уже решено.")
        return
    await q.answer()
    who = _who(req)
    if verdict == "no":
        req["status"] = "denied"
        _save(data)
        await q.edit_message_text(f"🚫 Отказано: {who}", parse_mode="HTML")
        try:
            await context.bot.send_message(req["chat_id"], "Владелец бота отклонил запрос на доступ.")
        except Exception:
            pass
        return

    await q.edit_message_text(f"⏳ Завожу {who}…", parse_mode="HTML")
    unix = _unix_name(req)
    key = req["username"] or f"id:{req['user_id']}"
    try:
        res = await asyncio.to_thread(subprocess.run, ["sudo", "-n", "sh", str(_SCRIPT), unix],
                                      capture_output=True, text=True, timeout=120)
        if res.returncode != 0:
            raise RuntimeError((res.stderr or res.stdout).strip()[-500:])
        workspace = Path(f"/home/{unix}/workspace")
        profile = users.add_guest(key, unix, workspace, req["user_id"], name=req.get("name"))
        await asyncio.to_thread(users.sync_guest_tokens, [profile])
    except Exception as e:
        logger.error(f"Guest provisioning for {unix} failed: {e}", exc_info=True)
        await q.edit_message_text(f"❌ Не удалось завести {who}: {html.escape(str(e))}\n\nЗаявка осталась открытой.",
                                  reply_markup=q.message.reply_markup, parse_mode="HTML")
        return
    req.update(status="approved", unix_user=unix, decided=time.time())
    _save(data)
    await q.edit_message_text(f"✅ Доступ открыт: {who} → {unix}, {workspace}", parse_mode="HTML")
    from src.web import auth as web_auth
    code = web_auth.issue_code(req["user_id"], key)
    try:
        await context.bot.send_message(
            req["chat_id"],
            "✅ Доступ открыт! Пишите сюда что угодно — отвечать будет Claude: можно просто "
            "спросить, прислать фото или документ, попросить напомнить о чём-то. Всё ваше — "
            "файлы и память — видите только вы.\n\n"
            f"Код для входа в веб-интерфейс ({settings.web_public_url}):\n\n{code}\n\n"
            "Живёт 5 минут; новый — командой /otp. Остальные команды — /help.")
    except Exception as e:
        logger.warning(f"Could not notify approved user: {e}")

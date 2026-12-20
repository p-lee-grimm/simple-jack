"""Заявки на вход в кабинет группы (sia, /home/admin/sia, a-maksimov.me/sia/).

Кабинет сам шлёт в чат мониторинга карточку «Пустить / Отказать» с callback_data
sia_ok_<id> / sia_no_<id>. Бот общий (@simplejackrobot), а апдейты получает только этот
процесс — поэтому нажатие ловим здесь и передаём решение кабинету в его внутренний API
(127.0.0.1, токен из файла кабинета). Хранит и решает всё сам кабинет; здесь только мост.
"""

import asyncio
import html
import json
import urllib.error
import urllib.request
from pathlib import Path

from telegram import Update
from telegram.ext import ContextTypes

from src.bot import users
from src.utils.logger import setup_logger

logger = setup_logger(__name__)

_URL = "http://127.0.0.1:8771/sia/internal/access/{rid}"
_TOKEN_FILE = Path("/home/admin/sia/data/internal-token")


def _post(rid: str, verdict: str) -> str:
    req = urllib.request.Request(
        _URL.format(rid=rid),
        data=json.dumps({"verdict": verdict}).encode(),
        headers={"Content-Type": "application/json", "X-Internal-Token": _TOKEN_FILE.read_text().strip()},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            return json.loads(res.read())["text"]
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:300]
        raise RuntimeError(f"кабинет ответил {e.code}: {body}") from None


async def decision(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not users.is_owner(q.from_user.id):
        await q.answer("Решает только владелец.", show_alert=True)
        return
    _, verdict, rid = q.data.split("_", 2)
    if verdict not in ("ok", "no") or not rid.isalnum():
        await q.answer("Непонятная кнопка.")
        return
    await q.answer()
    try:
        text = await asyncio.to_thread(_post, rid, verdict)
    except Exception as e:
        logger.error(f"sia access {rid} {verdict}: {e}")
        await q.edit_message_text(
            f"{q.message.text_html}\n\n❌ Не получилось передать решение кабинету: {html.escape(str(e))}",
            reply_markup=q.message.reply_markup, parse_mode="HTML")
        return
    await q.edit_message_text(text, parse_mode="HTML")

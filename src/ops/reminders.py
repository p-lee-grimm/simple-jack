"""Напоминания: Claude ставит их инструментами (встроенный MCP «reminders» в шлюзе),
бот присылает в личку в нужный момент. Хранение — data/reminders.json.

Время пользователь говорит по-человечески, Claude передаёт локальное
«YYYY-MM-DD HH:MM» в поясе пользователя (prefs.tz, ставится timezone_set).
Без пояса reminder_create откажет и попросит его узнать — иначе «в 9 утра»
у мамы в Краснодаре и у владельца в Испании разъедутся на часы.

Подтверждения на эти инструменты шлюз не спрашивает: они трогают только
напоминания самого пользователя.
"""

import asyncio
import json
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from config.settings import settings
from src.claude.session_manager import session_manager
from src.utils.logger import setup_logger

logger = setup_logger(__name__)

_PATH = Path(settings.data_dir) / "reminders.json"
REPEATS = {"none": "один раз", "daily": "каждый день", "weekdays": "по будням",
           "weekly": "каждую неделю", "monthly": "каждый месяц"}
MAX_PER_USER = 100


def _load() -> List[Dict[str, Any]]:
    try:
        return json.loads(_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []


def _save(items) -> None:
    tmp = _PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(_PATH)


def _tz(user_id: int) -> Optional[ZoneInfo]:
    name = session_manager.load_prefs(user_id).get("tz")
    try:
        return ZoneInfo(name) if name else None
    except ZoneInfoNotFoundError:
        return None


def _next(at: datetime, repeat: str) -> Optional[datetime]:
    """Следующее срабатывание после at (в том же поясе, с учётом перевода часов)."""
    if repeat == "daily":
        return at + timedelta(days=1)
    if repeat == "weekly":
        return at + timedelta(weeks=1)
    if repeat == "weekdays":
        nxt = at + timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt += timedelta(days=1)
        return nxt
    if repeat == "monthly":
        m = at.month % 12 + 1
        y = at.year + (at.month == 12)
        for day in (at.day, 30, 29, 28):
            try:
                return at.replace(year=y, month=m, day=day)
            except ValueError:
                continue
    return None


def _fmt(r: Dict[str, Any], tz: ZoneInfo) -> str:
    when = datetime.fromtimestamp(r["at"], tz).strftime("%d.%m.%Y %H:%M")
    rep = "" if r["repeat"] == "none" else f", {REPEATS[r['repeat']]}"
    return f"- id={r['id']} · {when}{rep} · {r['text']}"


async def loop(app) -> None:
    while True:
        now = time.time()
        items = _load()
        due = [r for r in items if r["at"] <= now]
        if due:
            keep = [r for r in items if r["at"] > now]
            for r in due:
                try:
                    await app.bot.send_message(r["user_id"], f"⏰ Напоминание: {r['text']}")
                except Exception as e:
                    logger.warning(f"Reminder {r['id']} send failed: {e}")
                    from src.ops import monitor
                    await monitor.notify(f"⚠️ Не доставил напоминание user {r['user_id']}: {e}",
                                         key=f"rem:{r['user_id']}", cooldown=3600)
                    if now - r["at"] < 3600:  # сеть моргнула — попробуем ещё в течение часа
                        keep.append(r)
                        continue
                from src.web import push
                await push.send(r["user_id"], "⏰ Напоминание", r["text"], url="./")
                tz = _tz(r["user_id"]) or ZoneInfo("UTC")
                nxt = _next(datetime.fromtimestamp(r["at"], tz), r["repeat"])
                while nxt is not None and nxt.timestamp() <= now:  # бот лежал — не слать пачку
                    nxt = _next(nxt, r["repeat"])
                if nxt is not None:
                    keep.append({**r, "at": nxt.timestamp()})
            _save(keep)
        await asyncio.sleep(20)


# --- MCP ---

def _s(d):
    return {"type": "string", "description": d}


TOOLS = [
    {"name": "timezone_set", "description": "Запомнить часовой пояс пользователя (IANA, например Europe/Moscow, "
     "Europe/Madrid). Если не знаешь — спроси, в каком городе пользователь.",
     "inputSchema": {"type": "object", "properties": {"tz": _s("IANA-имя пояса")}, "required": ["tz"]}},
    {"name": "reminder_create", "description": "Поставить напоминание: в нужный момент бот пришлёт пользователю "
     "сообщение в Telegram. Время — локальное время пользователя.",
     "inputSchema": {"type": "object", "properties": {
         "text": _s("Текст напоминания, как его прочтёт пользователь"),
         "at": _s("Когда, локальное время пользователя: 'YYYY-MM-DD HH:MM'"),
         "repeat": {"type": "string", "enum": list(REPEATS), "description": "Повтор, по умолчанию none"}},
         "required": ["text", "at"]}},
    {"name": "reminder_list", "description": "Список напоминаний пользователя и его текущее время.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "reminder_cancel", "description": "Отменить напоминание по id (из reminder_list).",
     "inputSchema": {"type": "object", "properties": {"id": _s("id напоминания")}, "required": ["id"]}},
]


def _call(user_id: int, name: str, a: Dict[str, Any]) -> str:
    if name == "timezone_set":
        try:
            ZoneInfo(a["tz"])
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"Не знаю пояс «{a['tz']}». Нужно IANA-имя, например Europe/Moscow.")
        session_manager.set_pref(user_id, "tz", a["tz"])
        now = datetime.now(ZoneInfo(a["tz"])).strftime("%d.%m.%Y %H:%M")
        return f"Пояс сохранён: {a['tz']}. Сейчас у пользователя {now}."

    tz = _tz(user_id)
    if tz is None:
        raise ValueError("Часовой пояс пользователя не задан. Спроси, в каком он городе, и вызови timezone_set.")
    items = _load()
    mine = [r for r in items if r["user_id"] == user_id]

    if name == "reminder_list":
        now = datetime.now(tz).strftime("%d.%m.%Y %H:%M, %A")
        lines = [_fmt(r, tz) for r in sorted(mine, key=lambda r: r["at"])]
        return f"Сейчас у пользователя: {now} ({tz.key}).\n" + ("\n".join(lines) or "Напоминаний нет.")

    if name == "reminder_create":
        try:
            local = datetime.strptime(a["at"].strip().replace("T", " ")[:16], "%Y-%m-%d %H:%M").replace(tzinfo=tz)
        except ValueError:
            raise ValueError("Время нужно в виде 'YYYY-MM-DD HH:MM'.")
        repeat = a.get("repeat") or "none"
        if repeat not in REPEATS:
            raise ValueError(f"repeat — одно из: {', '.join(REPEATS)}")
        if local.timestamp() <= time.time() - 60:
            raise ValueError(f"Это время уже прошло (сейчас {datetime.now(tz).strftime('%d.%m.%Y %H:%M')}).")
        if len(mine) >= MAX_PER_USER:
            raise ValueError("Слишком много напоминаний — сначала отмени ненужные.")
        r = {"id": uuid.uuid4().hex[:6], "user_id": user_id, "text": a["text"].strip()[:1000],
             "at": local.timestamp(), "repeat": repeat, "created": time.time()}
        items.append(r)
        _save(items)
        return "Поставлено: " + _fmt(r, tz)

    if name == "reminder_cancel":
        left = [r for r in items if not (r["user_id"] == user_id and r["id"] == a["id"])]
        if len(left) == len(items):
            raise ValueError(f"Нет напоминания с id={a['id']}.")
        _save(left)
        return "Отменено."
    raise ValueError(f"Нет такого инструмента: {name}")


async def handle_rpc(http, token, msg: Dict[str, Any], run) -> Optional[Dict[str, Any]]:
    mid, method = msg.get("id"), msg.get("method")
    if mid is None:
        return None
    if method == "initialize":
        result = {"protocolVersion": (msg.get("params") or {}).get("protocolVersion", "2025-06-18"),
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "simplejack-reminders", "version": "1.0"},
                  "instructions": "Напоминания пользователю в Telegram. «Напомни…» — reminder_create."}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        p = msg.get("params") or {}
        try:
            result = {"content": [{"type": "text", "text": _call(run.user_id, p.get("name", ""), p.get("arguments") or {})}]}
        except (ValueError, KeyError) as e:
            result = {"content": [{"type": "text", "text": f"Ошибка: {e}"}], "isError": True}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}

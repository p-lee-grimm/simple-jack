"""Сообщения в чат «Simple jack monitoring».

Чат назначает владелец командой /monitor_here (id лежит в data/monitoring.json —
его же читает внешний сторож ops/watchdog.py). Отсюда бот пишет то, что видит
сам: запуск, слетевший вход Claude, лимиты подписки, падения CLI, заявки на доступ.
Одинаковые сообщения (по key) не чаще cooldown.
"""

import json
import time
from pathlib import Path
from typing import Dict, Optional

from config.settings import settings
from src.utils.logger import setup_logger

logger = setup_logger(__name__)

_PATH = Path(settings.data_dir) / "monitoring.json"
_app = None
_last: Dict[str, float] = {}


def set_app(app) -> None:
    global _app
    _app = app


def chat_id() -> Optional[int]:
    try:
        return json.loads(_PATH.read_text())["chat_id"]
    except Exception:
        return None


def set_chat(cid: int, title: str) -> None:
    _PATH.write_text(json.dumps({"chat_id": cid, "title": title}, ensure_ascii=False))


async def notify(text: str, key: Optional[str] = None, cooldown: float = 600, **kwargs):
    """Отправить в чат мониторинга; вернуть Message или None. Никогда не бросает."""
    cid = chat_id()
    if _app is None or cid is None:
        return None
    if key is not None:
        if time.time() - _last.get(key, 0) < cooldown:
            return None
        _last[key] = time.time()
    try:
        return await _app.bot.send_message(cid, text[:4000], disable_web_page_preview=True, **kwargs)
    except Exception as e:
        logger.warning(f"Monitoring notify failed: {e}")
        return None

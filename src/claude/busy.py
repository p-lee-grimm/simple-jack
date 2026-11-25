"""Кто сейчас держит диалог: бот или веб-интерфейс.

Один и тот же session_id нельзя гонять двумя процессами Claude сразу — оба
дописывают один транскрипт CLI. Бот и веб живут в одном процессе и одном
event loop, так что хватает обычных множеств без блокировок.

Веб держит живой процесс CLI и после ответа (в простое) — его надо закрыть,
прежде чем бот запустит свой `--resume`. Для этого веб регистрирует web_release.
"""

from typing import Awaitable, Callable, Optional, Set

telegram_busy: Set[str] = set()

# web_release(session_id) -> True, если веб отпустил диалог (или не держал его);
# False — там прямо сейчас идёт генерация.
web_release: Optional[Callable[[str], Awaitable[bool]]] = None


async def acquire_for_telegram(session_id: str) -> bool:
    if session_id in telegram_busy:
        return False
    if web_release is not None and not await web_release(session_id):
        return False
    telegram_busy.add(session_id)
    return True


def release_telegram(session_id: str) -> None:
    telegram_busy.discard(session_id)


# Веб показывает открытым вкладкам, что происходит в боте с этим диалогом:
# web_notify(session_id, "user" | "done", message_dict_or_None)
web_notify: Optional[Callable[[str, str, Optional[dict]], None]] = None


def notify_web(session_id: str, kind: str, message: Optional[dict] = None) -> None:
    if web_notify is not None:
        try:
            web_notify(session_id, kind, message)
        except Exception:
            pass

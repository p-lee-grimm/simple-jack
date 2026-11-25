"""Фоновые задачи бота в его event loop (запускаются из post_init)."""

import asyncio

from src.utils.logger import setup_logger

logger = setup_logger(__name__)
_tasks = []


async def start_background(app) -> None:
    from src.ops import reminders
    _tasks.append(asyncio.create_task(_guard("reminders", reminders.loop, app)))


async def _guard(name, fn, app):
    """Перезапускать упавшую задачу, а не терять её молча."""
    while True:
        try:
            await fn(app)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Background task {name} crashed: {e}", exc_info=True)
            from src.ops import monitor
            await monitor.notify(f"⚠️ Фоновая задача «{name}» упала: {e}", key=f"bg:{name}", cooldown=3600)
            await asyncio.sleep(30)

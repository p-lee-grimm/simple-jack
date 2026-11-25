"""Веб-пуши: «Claude ответил», «ждёт разрешения», напоминания — даже при закрытой вкладке.

VAPID-ключи генерируются один раз (data/vapid.json, 600), подписки браузеров —
data/push_subs.json по user_id. Показывать ли уведомление, решает service worker
(static/sw.js): если открыт и виден тот же диалог — молчит.
На iPhone пуши работают только у сайта, добавленного на экран «Домой».
"""

import asyncio
import base64
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from config.settings import settings
from src.utils.logger import setup_logger

logger = setup_logger(__name__)

_KEYS = Path(settings.data_dir) / "vapid.json"
_SUBS = Path(settings.data_dir) / "push_subs.json"
_CONTACT = "mailto:noreply@a-maksimov.me"


def _keys() -> Dict[str, str]:
    try:
        return json.loads(_KEYS.read_text())
    except FileNotFoundError:
        pass
    from cryptography.hazmat.primitives import serialization
    from py_vapid import Vapid01
    v = Vapid01()
    v.generate_keys()
    priv = v.private_pem().decode()
    raw = v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    keys = {"private_pem": priv, "public": base64.urlsafe_b64encode(raw).rstrip(b"=").decode()}
    _KEYS.write_text(json.dumps(keys))
    _KEYS.chmod(0o600)
    return keys


def public_key() -> str:
    return _keys()["public"]


def _load() -> Dict[str, List[Dict[str, Any]]]:
    try:
        return json.loads(_SUBS.read_text())
    except FileNotFoundError:
        return {}


def _save(data) -> None:
    _SUBS.write_text(json.dumps(data))
    _SUBS.chmod(0o600)


def subscribe(user_id: int, sub: Dict[str, Any]) -> None:
    if not (isinstance(sub, dict) and isinstance(sub.get("endpoint"), str) and sub["endpoint"].startswith("https://")
            and isinstance(sub.get("keys"), dict)):
        raise ValueError("bad subscription")
    data = _load()
    subs = [s for s in data.get(str(user_id), []) if s["endpoint"] != sub["endpoint"]]
    subs.append({"endpoint": sub["endpoint"], "keys": {k: str(v) for k, v in sub["keys"].items()}})
    data[str(user_id)] = subs[-10:]
    _save(data)


def unsubscribe(user_id: int, endpoint: str) -> None:
    data = _load()
    data[str(user_id)] = [s for s in data.get(str(user_id), []) if s["endpoint"] != endpoint]
    _save(data)


def has_subs(user_id: int) -> bool:
    return bool(_load().get(str(user_id)))


def _send_sync(user_id: int, payload: str) -> None:
    from pywebpush import WebPushException, webpush
    keys = _keys()
    data = _load()
    subs = data.get(str(user_id), [])
    alive = []
    for s in subs:
        try:
            webpush(s, payload, vapid_private_key=keys["private_pem"],
                    vapid_claims={"sub": _CONTACT}, ttl=3600, timeout=10)
            alive.append(s)
        except WebPushException as e:
            code = getattr(e.response, "status_code", None)
            if code in (404, 410):  # подписку отозвали
                continue
            logger.warning(f"Push to user {user_id} failed: {e}")
            alive.append(s)
        except Exception as e:
            logger.warning(f"Push to user {user_id} failed: {e}")
            alive.append(s)
    if len(alive) != len(subs):
        data[str(user_id)] = alive
        _save(data)


async def send(user_id: int, title: str, body: str, url: str = "./", tag: Optional[str] = None) -> None:
    """Никогда не бросает."""
    if not has_subs(user_id):
        return
    payload = json.dumps({"title": title, "body": body[:200], "url": url, "tag": tag or url}, ensure_ascii=False)
    try:
        await asyncio.to_thread(_send_sync, user_id, payload)
    except Exception as e:
        logger.warning(f"Push failed: {e}")

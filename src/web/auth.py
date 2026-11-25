"""Вход в веб-интерфейс: одноразовый код из 6 эмодзи, выданный ботом по /otp.

Код не привязан к странице: сайт не знает, кто входит, пока код не введён,
поэтому код глобально уникален среди живых. Пространство 36^6 ≈ 2·10^9, код
живёт 5 минут, и каждая неудачная попытка (чья угодно) засчитывается всем живым
кодам — после 5 они сгорают. Плюс потолок неудач на IP. Перебор этим отсечён.

После входа — случайный токен в куке на 30 дней; на диске лежит только его
sha256 (data/web_sessions.json), так что утёкший файл войти не даёт.
"""

import hashlib
import json
import secrets
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from config.settings import settings
from src.utils.logger import setup_logger

logger = setup_logger(__name__)

# 36 эмодзи из одного кодпоинта с эмодзи-представлением по умолчанию: без ZWJ,
# цветов кожи и вариационных селекторов — одинаково рисуются везде.
EMOJI: Tuple[str, ...] = (
    "🍎", "🍋", "🍇", "🍉", "🍒", "🥕",
    "🌽", "🍄", "🌵", "🌻", "🌙", "⭐",
    "🔥", "💧", "⚡", "🌈", "🐶", "🐱",
    "🐭", "🐸", "🐵", "🐧", "🐢", "🐙",
    "🦊", "🐝", "🦋", "🐳", "🚗", "🚀",
    "⚽", "🎸", "🎈", "🔑", "💎", "🎩",
)
assert len(EMOJI) == 36 and len(set(EMOJI)) == 36

CODE_LEN = 6
CODE_TTL = 5 * 60
MAX_FAILS_PER_CODE = 5
IP_FAIL_WINDOW = 15 * 60
IP_MAX_FAILS = 10
WEB_SESSION_TTL = 30 * 24 * 3600
COOKIE_NAME = "ccw_session"


@dataclass
class _Code:
    user_id: int
    username: str
    expires: float
    fails: int = 0
    serial: int = 0


# Чем кончился код — для отсчёта на кнопке в боте: serial -> used | replaced | burned
_ended: Dict[int, str] = {}
_serial = 0


@dataclass
class WebUser:
    user_id: int
    username: str


_codes: Dict[Tuple[int, ...], _Code] = {}
_ip_fails: Dict[str, List[float]] = {}


def _prune() -> None:
    now = time.time()
    for k in [k for k, c in _codes.items() if c.expires < now or c.fails >= MAX_FAILS_PER_CODE]:
        c = _codes.pop(k)
        if c.fails >= MAX_FAILS_PER_CODE:
            _ended[c.serial] = "burned"
    for ip in list(_ip_fails):
        _ip_fails[ip] = [t for t in _ip_fails[ip] if t > now - IP_FAIL_WINDOW]
        if not _ip_fails[ip]:
            del _ip_fails[ip]


def issue_code(user_id: int, username: str) -> str:
    """New code for the user (their previous one, if any, stops working)."""
    _prune()
    global _serial
    for k in [k for k, c in _codes.items() if c.user_id == user_id]:
        _ended[_codes.pop(k).serial] = "replaced"
    while True:
        key = tuple(secrets.randbelow(len(EMOJI)) for _ in range(CODE_LEN))
        if key not in _codes:
            break
    _serial += 1
    _codes[key] = _Code(user_id, username, time.time() + CODE_TTL, serial=_serial)
    logger.info(f"Issued web login code for user {user_id}")
    return " ".join(EMOJI[i] for i in key)


def last_serial() -> int:
    """Номер последнего выданного кода (сразу после issue_code — его номер)."""
    return _serial


def code_state(serial: int) -> str:
    """active | used | replaced | burned | expired."""
    now = time.time()
    for c in _codes.values():
        if c.serial == serial:
            if c.fails >= MAX_FAILS_PER_CODE:
                return "burned"
            return "active" if c.expires > now else "expired"
    return _ended.get(serial, "expired")


class TooManyAttempts(Exception):
    pass


def redeem_code(indices: List[int], ip: str) -> Optional[WebUser]:
    _prune()
    if len(_ip_fails.get(ip, [])) >= IP_MAX_FAILS:
        raise TooManyAttempts()
    key = tuple(indices)
    code = _codes.pop(key, None) if len(key) == CODE_LEN else None
    if code is not None:
        _ended[code.serial] = "used"
    if code is None:
        _ip_fails.setdefault(ip, []).append(time.time())
        for c in _codes.values():
            c.fails += 1
        logger.warning(f"Wrong web login code from {ip}")
        return None
    logger.info(f"Web login for user {code.user_id} from {ip}")
    return WebUser(code.user_id, code.username)


# --- сессии браузера ---

def _sessions_path():
    return settings.sessions_dir.parent / "web_sessions.json"


def _load() -> Dict[str, dict]:
    try:
        with open(_sessions_path(), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        logger.error(f"Failed to load web sessions: {e}")
        return {}


def _save(data: Dict[str, dict]) -> None:
    path = _sessions_path()
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    tmp.chmod(0o600)
    tmp.replace(path)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(user: WebUser) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    data = {k: v for k, v in _load().items() if v.get("expires", 0) > now}
    data[_hash(token)] = {"user_id": user.user_id, "username": user.username,
                          "created": now, "expires": now + WEB_SESSION_TTL}
    _save(data)
    return token


def session_user(token: Optional[str]) -> Optional[WebUser]:
    if not token:
        return None
    entry = _load().get(_hash(token))
    if not entry or entry.get("expires", 0) < time.time():
        return None
    return WebUser(entry["user_id"], entry["username"])


def drop_session(token: Optional[str]) -> None:
    if not token:
        return
    data = _load()
    if data.pop(_hash(token), None) is not None:
        _save(data)

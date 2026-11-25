"""OAuth для удалённых MCP-серверов (спецификация MCP Authorization).

Поток: discovery (WWW-Authenticate → protected resource metadata → authorization
server metadata) → динамическая регистрация клиента (RFC 7591, один раз на
провайдера) → authorization code + PKCE S256 → токены пользователя.

Токены лежат в data/connections/user_<id>/<provider>.json (600, владелец —
admin). Гостевой Claude их не видит: /home/admin закрыт гостям ACL, а в процесс
Claude попадает только ключ локального шлюза (см. gateway.py).
"""

import asyncio
import base64
import hashlib
import json
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlencode, urlparse

import aiohttp

from config.settings import settings
from src.utils.logger import setup_logger

logger = setup_logger(__name__)


@dataclass(frozen=True)
class Provider:
    key: str          # имя MCP-сервера для CLI: инструменты будут mcp__<key>__*
    title: str
    mcp_url: Optional[str]  # удалённый MCP; None — MCP-сервер встроен в шлюз (local)
    description: str
    # Свой OAuth-клиент вместо discovery + динамической регистрации:
    # authorize, token, revoke, scope, client_id, client_secret, extra (доп. параметры)
    auth: Optional[Dict[str, Any]] = None

    @property
    def local(self) -> bool:
        return self.mcp_url is None


PROVIDERS: Dict[str, Provider] = {
    "notion": Provider(
        "notion", "Notion", "https://mcp.notion.com/mcp",
        "Страницы и базы данных Notion: искать, читать, создавать и править.",
    ),
}

if settings.google_client_id:
    PROVIDERS["google"] = Provider(
        "google", "Google", None,
        "Диск, Документы, Таблицы, Календарь и Gmail: искать, читать, создавать и править; "
        "письма — только черновики, отправка вручную.",
        auth={
            "authorize": "https://accounts.google.com/o/oauth2/v2/auth",
            "token": "https://oauth2.googleapis.com/token",
            "revoke": "https://oauth2.googleapis.com/revoke",
            # drive — весь Диск: иначе Claude не увидит уже существующие файлы;
            # Docs и Sheets API принимают тот же scope
            "scope": ("openid email https://www.googleapis.com/auth/drive "
                      "https://www.googleapis.com/auth/calendar "
                      "https://www.googleapis.com/auth/gmail.readonly "
                      "https://www.googleapis.com/auth/gmail.compose"),
            "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret,
            # offline + consent — чтобы точно выдали refresh token
            "extra": {"access_type": "offline", "prompt": "consent", "include_granted_scopes": "true"},
        },
    )

STATE_TTL = 15 * 60
REFRESH_MARGIN = 120  # обновлять токен, если до истечения меньше 2 минут


def _root() -> Path:
    p = Path(settings.data_dir) / "connections"
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    return p


def _write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    tmp.chmod(0o600)
    tmp.replace(path)


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except Exception as e:
        logger.error(f"Failed to read {path}: {e}")
        return None


def _token_path(user_id: int, provider: str) -> Path:
    return _root() / f"user_{user_id}" / f"{provider}.json"


def load_token(user_id: int, provider: str) -> Optional[Dict[str, Any]]:
    return _read_json(_token_path(user_id, provider))


def connected(user_id: int) -> Dict[str, Dict[str, Any]]:
    """{provider: token} — только реально подключённые и известные провайдеры."""
    out = {}
    for key in PROVIDERS:
        tok = load_token(user_id, key)
        if tok and tok.get("access_token"):
            out[key] = tok
    return out


def status(user_id: int) -> list:
    res = []
    for key, p in PROVIDERS.items():
        tok = load_token(user_id, key)
        res.append({
            "key": key, "title": p.title, "description": p.description,
            "connected": bool(tok and tok.get("access_token")),
            "broken": bool(tok and tok.get("broken")),
            # подключили до расширения доступов (например, до Календаря) — нужен повторный вход
            # (до этой версии scope не сохраняли — такой токен тоже считаем старым)
            "needs_upgrade": bool(tok and tok.get("access_token") and p.auth and not (
                set(p.auth["scope"].split()) - {"openid", "email"} <= set((tok.get("scope") or "").split()))),
            "account": (tok or {}).get("account"),
            "since": (tok or {}).get("connected_at"),
        })
    return res


# --- discovery и регистрация клиента ---

_meta_cache: Dict[str, Dict[str, Any]] = {}


async def _discover(http: aiohttp.ClientSession, provider: Provider) -> Dict[str, Any]:
    if provider.key in _meta_cache:
        return _meta_cache[provider.key]
    if provider.auth:
        a = provider.auth
        meta = {"resource": None, "scope": a["scope"], "extra": a.get("extra", {}),
                "as": {"authorization_endpoint": a["authorize"], "token_endpoint": a["token"],
                       "revocation_endpoint": a.get("revoke")}}
        _meta_cache[provider.key] = meta
        return meta
    async with http.post(provider.mcp_url, json={"jsonrpc": "2.0", "id": 0, "method": "ping"},
                         headers={"Accept": "application/json, text/event-stream"}) as r:
        www = r.headers.get("WWW-Authenticate", "")
    m = re.search(r'resource_metadata="([^"]+)"', www)
    u = urlparse(provider.mcp_url)
    prm_url = m.group(1) if m else f"{u.scheme}://{u.netloc}/.well-known/oauth-protected-resource"
    async with http.get(prm_url) as r:
        prm = await r.json(content_type=None)
    issuer = prm["authorization_servers"][0].rstrip("/")
    async with http.get(issuer + "/.well-known/oauth-authorization-server") as r:
        asm = await r.json(content_type=None)
    meta = {"resource": prm.get("resource", provider.mcp_url), "as": asm,
            "scope": " ".join(prm.get("scopes_supported", [])) or None}
    _meta_cache[provider.key] = meta
    return meta


def redirect_uri(provider: str) -> str:
    return settings.web_public_url.rstrip("/") + f"/oauth/{provider}/callback"


async def _client(http: aiohttp.ClientSession, provider: Provider, meta: Dict[str, Any]) -> Dict[str, Any]:
    if provider.auth:
        return {"client_id": provider.auth["client_id"], "client_secret": provider.auth.get("client_secret"),
                "redirect_uri": redirect_uri(provider.key)}
    path = _root() / "clients" / f"{provider.key}.json"
    client = _read_json(path)
    if client and client.get("redirect_uri") == redirect_uri(provider.key):
        return client
    body = {
        "client_name": "Simple Jack · Claude",
        "redirect_uris": [redirect_uri(provider.key)],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    async with http.post(meta["as"]["registration_endpoint"], json=body) as r:
        data = await r.json(content_type=None)
        if r.status >= 300 or "client_id" not in data:
            raise RuntimeError(f"Регистрация клиента в {provider.title} не удалась: {r.status} {data}")
    client = {"client_id": data["client_id"], "client_secret": data.get("client_secret"),
              "redirect_uri": redirect_uri(provider.key)}
    _write_json(path, client)
    logger.info(f"Registered OAuth client for {provider.key}")
    return client


# --- авторизация ---

_states: Dict[str, Dict[str, Any]] = {}


def _http() -> aiohttp.ClientSession:
    return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30),
                                 headers={"User-Agent": "simplejack-claude/1.0"})


async def start(user_id: int, provider_key: str) -> str:
    """URL, на который отправить браузер пользователя."""
    provider = PROVIDERS[provider_key]
    now = time.time()
    for k in [k for k, v in _states.items() if v["created"] < now - STATE_TTL]:
        del _states[k]
    async with _http() as http:
        meta = await _discover(http, provider)
        client = await _client(http, provider, meta)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(24)
    _states[state] = {"user_id": user_id, "provider": provider_key, "verifier": verifier, "created": now}
    params = {
        "response_type": "code", "client_id": client["client_id"],
        "redirect_uri": client["redirect_uri"], "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256",
        **meta.get("extra", {}),
    }
    if meta.get("resource"):
        params["resource"] = meta["resource"]
    if meta.get("scope"):
        params["scope"] = meta["scope"]
    return meta["as"]["authorization_endpoint"] + "?" + urlencode(params)


def _token_fields(data: Dict[str, Any], old: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    tok = dict(old or {})
    tok["access_token"] = data["access_token"]
    if data.get("refresh_token"):
        tok["refresh_token"] = data["refresh_token"]
    tok["expires_at"] = time.time() + float(data["expires_in"]) if data.get("expires_in") else None
    if data.get("scope"):
        tok["scope"] = data["scope"]
    tok.pop("broken", None)
    return tok


async def _token_request(http, provider: Provider, form: Dict[str, str]) -> Dict[str, Any]:
    meta = await _discover(http, provider)
    client = await _client(http, provider, meta)
    form = {**form, "client_id": client["client_id"]}
    if meta.get("resource"):
        form["resource"] = meta["resource"]
    if client.get("client_secret"):
        form["client_secret"] = client["client_secret"]
    async with http.post(meta["as"]["token_endpoint"], data=form,
                         headers={"Accept": "application/json"}) as r:
        data = await r.json(content_type=None)
        if r.status >= 300 or "access_token" not in data:
            raise RuntimeError(f"{r.status} {data.get('error', '')} {data.get('error_description', '')}".strip())
        return data


async def finish(state: str, code: str) -> Dict[str, Any]:
    """Обменять code на токены. Возвращает {"user_id", "provider"}."""
    st = _states.pop(state, None)
    if st is None or st["created"] < time.time() - STATE_TTL:
        raise RuntimeError("Ссылка входа устарела — начни подключение заново")
    provider = PROVIDERS[st["provider"]]
    async with _http() as http:
        data = await _token_request(http, provider, {
            "grant_type": "authorization_code", "code": code,
            "redirect_uri": redirect_uri(provider.key), "code_verifier": st["verifier"],
        })
    tok = _token_fields(data)
    tok["connected_at"] = time.time()
    tok["account"] = _account_name(data)
    _write_json(_token_path(st["user_id"], provider.key), tok)
    logger.info(f"User {st['user_id']} connected {provider.key}")
    return {"user_id": st["user_id"], "provider": provider.key}


def _account_name(data: Dict[str, Any]) -> Optional[str]:
    if isinstance(data.get("id_token"), str):  # Google: email из id_token (пришёл по TLS от token endpoint)
        try:
            payload = data["id_token"].split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            if claims.get("email"):
                return claims["email"]
        except Exception:
            pass
    for k in ("workspace_name", "account", "email", "name"):
        if isinstance(data.get(k), str):
            return data[k]
    return None


_refresh_locks: Dict[tuple, asyncio.Lock] = {}


async def access_token(user_id: int, provider_key: str, force: bool = False) -> Optional[str]:
    """Действующий access token (обновит при необходимости); None — подключения нет/сломалось."""
    lock = _refresh_locks.setdefault((user_id, provider_key), asyncio.Lock())
    async with lock:
        tok = load_token(user_id, provider_key)
        if not tok or not tok.get("access_token"):
            return None
        exp = tok.get("expires_at")
        if not force and (exp is None or exp - time.time() > REFRESH_MARGIN):
            return tok["access_token"]
        if not tok.get("refresh_token"):
            return None if force else tok["access_token"]
        try:
            async with _http() as http:
                data = await _token_request(http, PROVIDERS[provider_key], {
                    "grant_type": "refresh_token", "refresh_token": tok["refresh_token"]})
        except Exception as e:
            logger.warning(f"Refresh of {provider_key} for user {user_id} failed: {e}")
            tok["broken"] = True
            _write_json(_token_path(user_id, provider_key), tok)
            return None
        tok = _token_fields(data, tok)
        _write_json(_token_path(user_id, provider_key), tok)
        return tok["access_token"]


async def disconnect(user_id: int, provider_key: str) -> None:
    path = _token_path(user_id, provider_key)
    tok = _read_json(path)
    path.unlink(missing_ok=True)
    if not tok:
        return
    provider = PROVIDERS[provider_key]
    try:  # отозвать на стороне сервиса — по возможности, без гарантий
        async with _http() as http:
            meta = await _discover(http, provider)
            client = await _client(http, provider, meta)
            url = meta["as"].get("revocation_endpoint")
            if url:
                for kind in ("refresh_token", "access_token"):
                    if tok.get(kind):
                        await http.post(url, data={"token": tok[kind], "token_type_hint": kind,
                                                   "client_id": client["client_id"]})
    except Exception as e:
        logger.info(f"Revocation for {provider_key} failed (ignored): {e}")
    logger.info(f"User {user_id} disconnected {provider_key}")

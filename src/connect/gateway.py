"""Локальный MCP-шлюз: CLI ↔ шлюз (127.0.0.1) ↔ удалённый MCP-сервер сервиса.

Зачем не отдавать CLI токен напрямую:
  * токен не попадает ни в процесс Claude, ни в аргументы sudo/ps, ни на диск
    гостя — у Claude только ключ запуска, живущий, пока жив процесс;
  * шлюз сам обновляет access token по refresh token — долгий диалог не падает
    на истёкшем токене;
  * подтверждение записи держится здесь, а не в правах CLI: у гостей CLI идёт с
    --dangerously-skip-permissions, но без шлюза у их Claude просто нет токена.

Правило: инструмент с annotations.readOnlyHint=true (из tools/list сервера) —
без вопросов; всё остальное (создать/изменить/удалить) — подтверждение кнопкой
там, откуда идёт диалог (веб-карточка или сообщение в Telegram).
"""

import asyncio
import json
import pwd
import secrets
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set

import aiohttp
from aiohttp import web

from config.settings import settings
from src.bot.users import UserProfile
from src.connect import google_mcp, oauth
from src.ops import publish, reminders
from src.utils.logger import setup_logger

logger = setup_logger(__name__)

# confirm(item) -> "once" | "session" | "deny" (None = нет ответа → deny)
Confirm = Callable[[Dict[str, Any]], Awaitable[Optional[str]]]

DETAIL_MAX = 1500
_FORWARD_REQ = ("Content-Type", "Accept", "Mcp-Session-Id", "Mcp-Protocol-Version", "Last-Event-ID")
_FORWARD_RESP = ("Content-Type", "Mcp-Session-Id")


@dataclass
class Run:
    key: str
    user_id: int
    profile: UserProfile
    confirm: Optional[Confirm]
    providers: List[str]
    config_path: Optional[Path] = None
    approved: Set[str] = field(default_factory=set)

    @property
    def args(self) -> List[str]:
        args = [] if self.profile.is_owner else ["--strict-mcp-config"]
        if self.config_path:
            args += ["--mcp-config", str(self.config_path)]
        return args

    @property
    def allowed_tools(self) -> List[str]:
        """Для владельца: пустить mcp__<p> без вопросов CLI — спрашивает шлюз."""
        return [f"mcp__{p}" for p in self.providers]

    async def close(self) -> None:
        _runs.pop(self.key, None)
        if self.config_path is None:
            return
        path, self.config_path = self.config_path, None
        if self.profile.is_owner:
            path.unlink(missing_ok=True)
        else:
            await asyncio.to_thread(subprocess.run, ["sudo", "-n", "-u", self.profile.run_as, "--", "rm", "-f", "--", str(path)],
                                    capture_output=True, timeout=20)


_runs: Dict[str, Run] = {}
# (user_id, provider) -> {tool_name: read_only}
_readonly: Dict[tuple, Dict[str, bool]] = {}


def _guest_dir(profile: UserProfile) -> Path:
    return Path(pwd.getpwnam(profile.run_as).pw_dir) / ".config" / "claude-bot"


async def open_run(user_id: int, profile: UserProfile, confirm: Optional[Confirm]) -> Run:
    """Подготовить MCP для одного процесса CLI. Обязательно закрыть через run.close()."""
    providers = list(BUILTIN) + list(oauth.connected(user_id))
    run = Run(secrets.token_urlsafe(24), user_id, profile, confirm, providers)
    cfg = {"mcpServers": {p: {
        "type": "http",
        "url": f"http://127.0.0.1:{settings.web_port}/mcp/{p}",
        "headers": {"X-MCP-Run": run.key},
    } for p in providers}}
    data = json.dumps(cfg).encode()
    name = f"mcp-{run.key[:12]}.json"
    if profile.is_owner:
        path = Path(settings.data_dir) / "connections" / "runs" / name
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_bytes(data)
        path.chmod(0o600)
    else:  # конфиг должен читать гостевой CLI — кладём в папку гостя его же правами
        path = _guest_dir(profile) / name
        await asyncio.to_thread(subprocess.run, [
            "sudo", "-n", "-u", profile.run_as, "-H", "--", "sh", "-c",
            'umask 077; mkdir -p "$(dirname "$1")" && cat > "$1"', "_", str(path)],
            input=data, check=True, capture_output=True, timeout=20)
    run.config_path = path
    _runs[run.key] = run
    return run


# Встроенные сервисы — есть у всех без подключения; подтверждений не спрашиваем:
# трогают только данные самого пользователя в боте
BUILTIN = {"reminders": "Напоминания", "publish": "Публикации"}
# …из них без подтверждений вообще; у остальных — по readOnlyHint, как у внешних
NO_CONFIRM = {"reminders"}


def _title(provider: str) -> str:
    return BUILTIN.get(provider) or oauth.PROVIDERS[provider].title


def _is_local(provider: str) -> bool:
    return provider in BUILTIN or oauth.PROVIDERS[provider].local


def forget_tools(user_id: int, provider: str) -> None:
    _readonly.pop((user_id, provider), None)


# --- прокси ---

_http: Optional[aiohttp.ClientSession] = None


def _session() -> aiohttp.ClientSession:
    global _http
    if _http is None or _http.closed:
        _http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=20, sock_read=900),
                                      headers={"User-Agent": "simplejack-claude/1.0"})
    return _http


def _rpc_error(msg_id: Any, text: str) -> web.Response:
    return web.json_response({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32001, "message": text}})


def _tool_denied(msg_id: Any, text: str) -> web.Response:
    return web.json_response({"jsonrpc": "2.0", "id": msg_id,
                              "result": {"content": [{"type": "text", "text": text}], "isError": True}})


def _messages_from_body(ctype: str, body: bytes) -> List[Dict[str, Any]]:
    try:
        if "text/event-stream" in ctype:
            out = []
            for line in body.decode("utf-8", "replace").splitlines():
                if line.startswith("data:"):
                    try:
                        out.append(json.loads(line[5:].strip()))
                    except json.JSONDecodeError:
                        pass
            return out
        data = json.loads(body)
        return data if isinstance(data, list) else [data]
    except Exception:
        return []


def _summary(args: Dict[str, Any]) -> str:
    for k in ("title", "query", "name", "page_id", "url", "database_id"):
        v = args.get(k)
        if isinstance(v, str) and v:
            return v[:120]
    for v in args.values():
        if isinstance(v, str) and v:
            return v[:120]
    return ""


async def _check_call(run: Run, provider: str, msg: Dict[str, Any]) -> Optional[str]:
    """None — можно; иначе текст отказа для Claude."""
    params = msg.get("params") or {}
    tool = params.get("name", "")
    args = params.get("arguments") or {}
    if provider in NO_CONFIRM or _readonly.get((run.user_id, provider), {}).get(tool) is True or tool in run.approved:
        return None
    if run.confirm is None:
        return "Это действие меняет данные, а подтвердить его здесь некому — отказано."
    detail = json.dumps(args, ensure_ascii=False, indent=1)
    item = {"provider": _title(provider), "tool": f"{_title(provider)}: {tool}",
            "summary": _summary(args),
            "detail": detail if len(detail) <= DETAIL_MAX else detail[:DETAIL_MAX] + "\n…"}
    try:
        level = await run.confirm(item)
    except Exception as e:
        logger.error(f"MCP confirm failed: {e}", exc_info=True)
        level = None
    if level == "session":
        run.approved.add(tool)
    if level in ("once", "session", "always"):
        return None
    return "Пользователь отклонил это действие. Не повторяй его без новой просьбы."


async def handle(request: web.Request) -> web.StreamResponse:
    # только напрямую с localhost: всё, что прошло через nginx, несёт X-Real-IP
    if request.headers.get("X-Real-IP") or request.remote not in ("127.0.0.1", "::1"):
        return web.Response(status=403)
    provider = request.match_info["provider"]
    run = _runs.get(request.headers.get("X-MCP-Run", ""))
    if run is None or provider not in run.providers:
        return web.Response(status=403)
    title = _title(provider)

    body = await request.read() if request.method == "POST" else b""
    msgs = _messages_from_body("application/json", body) if body else []
    first_id = next((m.get("id") for m in msgs if "id" in m), None)
    for m in msgs:
        if m.get("method") == "tools/call":
            denied = await _check_call(run, provider, m)
            if denied:
                return _tool_denied(m.get("id"), denied)

    if _is_local(provider):
        if request.method != "POST":
            return web.Response(status=405)  # SSE-поток от сервера нам не нужен
        return await _local(run, provider, msgs, first_id, batch=body.lstrip().startswith(b"["))

    headers = {h: request.headers[h] for h in _FORWARD_REQ if h in request.headers}
    for attempt in (0, 1):
        token = await oauth.access_token(run.user_id, provider, force=attempt == 1)
        if not token:
            text = (f"Подключение к {title} истекло или отозвано. Попроси пользователя переподключить "
                    f"его на странице «Подключения»: {settings.web_public_url}#connections")
            return _rpc_error(first_id, text) if first_id is not None else web.Response(status=502, text=text)
        up_headers = {**headers, "Authorization": f"Bearer {token}"}
        resp = await _session().request(request.method, oauth.PROVIDERS[provider].mcp_url,
                                        data=body or None, headers=up_headers)
        if resp.status == 401 and attempt == 0:
            resp.release()
            continue
        break

    if resp.status == 401:  # даже после обновления — CLI не должен начать свой OAuth
        resp.release()
        return _rpc_error(first_id, f"{title} не принял токен. Нужно переподключить {title}.")

    out_headers = {h: resp.headers[h] for h in _FORWARD_RESP if h in resp.headers}
    if request.method == "GET":  # долгий SSE-поток сервера → отдаём как есть
        out = web.StreamResponse(status=resp.status, headers=out_headers)
        await out.prepare(request)
        try:
            async for chunk in resp.content.iter_any():
                await out.write(chunk)
        except (ConnectionResetError, asyncio.CancelledError, aiohttp.ClientError):
            pass
        finally:
            resp.release()
        return out

    data = await resp.read()
    resp.release()
    if any(m.get("method") == "tools/list" for m in msgs):
        _cache_tools(run, provider, _messages_from_body(resp.headers.get("Content-Type", ""), data))
    return web.Response(status=resp.status, body=data, headers=out_headers)


def _cache_tools(run: Run, provider: str, replies: List[Dict[str, Any]]) -> None:
    for m in replies:
        tools = (m.get("result") or {}).get("tools")
        if isinstance(tools, list):
            cache = _readonly.setdefault((run.user_id, provider), {})
            for t in tools:
                cache[t.get("name")] = bool((t.get("annotations") or {}).get("readOnlyHint"))


# MCP-серверы, встроенные в шлюз: provider -> handle_rpc(http, token, msg, run)
_LOCAL = {"google": lambda http, token, msg, run: google_mcp.handle_rpc(
              http, token, msg, (oauth.load_token(run.user_id, "google") or {}).get("scope")),
          "reminders": reminders.handle_rpc,
          "publish": publish.handle_rpc}


async def _local(run: Run, provider: str, msgs: List[Dict[str, Any]], first_id: Any, batch: bool) -> web.Response:
    title = _title(provider)
    handler = _LOCAL[provider]
    for attempt in (0, 1):
        token = None if provider in BUILTIN else await oauth.access_token(run.user_id, provider, force=attempt == 1)
        if not token and provider not in BUILTIN:
            return _rpc_error(first_id, f"Подключение к {title} истекло или отозвано. Попроси пользователя "
                                        f"переподключить его: {settings.web_public_url}#connections")
        try:
            replies = [r for m in msgs if (r := await handler(_session(), token, m, run)) is not None]
            break
        except google_mcp.TokenRejected:
            if attempt == 1:
                return _rpc_error(first_id, f"{title} не принял токен. Нужно переподключить {title}.")
    _cache_tools(run, provider, replies)
    if not replies:
        return web.Response(status=202)
    return web.json_response(replies if batch else replies[0])


async def shutdown() -> None:
    for run in list(_runs.values()):
        await run.close()
    if _http is not None and not _http.closed:
        await _http.close()

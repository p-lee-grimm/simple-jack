"""HTTP-сервер веб-интерфейса (aiohttp), крутится в том же event loop, что и бот.

Снаружи: https://a-maksimov.me/simplejack/apps/claude/ — nginx срезает префикс
и проксирует сюда (127.0.0.1:web_port). Фронтенд ходит относительными путями.

Живые обновления диалога — Server-Sent Events: при подключении клиент получает
полный снимок (история + текущий ход + ждущие разрешения), дальше — дельты.
Переподключение = новый снимок, так что потерять что-то нельзя.
"""

import asyncio
import json
import mimetypes
import re
import time
import uuid
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from aiohttp import web

from config.settings import settings
from src.bot.users import get_profile, read_file_as, delete_file_as
from src.claude import busy
from src.claude.executor import MODEL_ALIASES, EFFORT_LEVELS
from src.claude.session_manager import session_manager
from src.media.downloader import copy_to_workspace, resize_image_if_needed
from src.utils.logger import setup_logger
from src.connect import gateway, oauth
from src.ops import publish
from src.web import auth, live

logger = setup_logger(__name__)

STATIC = Path(__file__).parent / "static"
PREFIX = urlparse(settings.web_public_url).path or "/"
INLINE_IMAGES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                 ".gif": "image/gif", ".webp": "image/webp"}
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY",
}
PAGE_CSP = ("default-src 'self'; img-src 'self' blob: data:; style-src 'self'; script-src 'self'; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")


def _json(data, status=200):
    return web.json_response(data, status=status, dumps=lambda o: json.dumps(o, ensure_ascii=False))


def _err(text: str, status: int):
    return _json({"error": text}, status)


def _ip(request: web.Request) -> str:
    return request.headers.get("X-Real-IP") or request.remote or "?"


@web.middleware
async def middleware(request: web.Request, handler):
    path = request.path
    if path.startswith("/pub/"):  # публичные артефакты (/docs/<token> через nginx) — свои заголовки
        return await handler(request)
    if path.startswith("/mcp/") or (path.startswith("/oauth/") and path.endswith("/callback")):
        # /mcp — шлюз для CLI (свой ключ запуска, только localhost);
        # callback — кросс-сайтовый возврат от сервиса, кука SameSite=Strict
        # в нём не придёт, пользователя определяет одноразовый state
        resp = await handler(request)
        for k, v in SECURITY_HEADERS.items():
            resp.headers.setdefault(k, v)
        return resp
    if request.method not in ("GET", "HEAD") and path.startswith("/api/"):
        # куки SameSite=Strict + проверка Origin — от CSRF
        origin = request.headers.get("Origin")
        if origin and urlparse(origin).netloc != request.headers.get("Host", ""):
            return _err("bad origin", 403)
    if path.startswith("/api/") and path not in ("/api/config", "/api/login"):
        user = auth.session_user(request.cookies.get(auth.COOKIE_NAME))
        profile = get_profile(user.username, user.user_id) if user else None
        if profile is None:  # гостя убрали из GUEST_USERS — вход тоже пропадает
            return _err("unauthorized", 401)
        request["user"] = user
        request["profile"] = profile
    resp = await handler(request)
    for k, v in SECURITY_HEADERS.items():
        resp.headers.setdefault(k, v)
    return resp


# --- страница ---

async def index(request: web.Request):
    resp = web.FileResponse(STATIC / "index.html")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["Content-Security-Policy"] = PAGE_CSP
    return resp


# --- вход ---

async def config(request: web.Request):
    return _json({"emoji": auth.EMOJI, "codeLen": auth.CODE_LEN})


async def login(request: web.Request):
    try:
        body = await request.json()
        code = [int(i) for i in body.get("code", [])]
    except Exception:
        return _err("bad request", 400)
    if len(code) != auth.CODE_LEN or not all(0 <= i < len(auth.EMOJI) for i in code):
        return _err("Нужно ровно 6 эмодзи", 400)
    try:
        user = auth.redeem_code(code, _ip(request))
    except auth.TooManyAttempts:
        return _err("Слишком много неверных попыток. Подожди 15 минут.", 429)
    if user is None or get_profile(user.username, user.user_id) is None:
        return _err("Код неверный или устарел. Запроси новый: /otp в боте.", 403)
    token = auth.create_session(user)
    resp = _json({"ok": True})
    resp.set_cookie(auth.COOKIE_NAME, token, max_age=auth.WEB_SESSION_TTL, path=PREFIX,
                    secure=True, httponly=True, samesite="Strict")
    return resp


async def logout(request: web.Request):
    auth.drop_session(request.cookies.get(auth.COOKIE_NAME))
    resp = _json({"ok": True})
    resp.del_cookie(auth.COOKIE_NAME, path=PREFIX)
    return resp


async def me(request: web.Request):
    user, profile = request["user"], request["profile"]
    prefs = session_manager.load_prefs(user.user_id)
    return _json({"username": profile.display, "is_owner": profile.is_owner,
                  "workspace": str(profile.workspace_dir),
                  "model": prefs.get("model"), "effort": prefs.get("effort"),
                  "models": MODEL_ALIASES, "efforts": EFFORT_LEVELS})


async def set_prefs(request: web.Request):
    user = request["user"]
    body = await request.json()
    for key, allowed in (("model", MODEL_ALIASES), ("effort", EFFORT_LEVELS)):
        if key in body:
            value = body[key] or None
            if value is not None and value not in allowed:
                return _err(f"unknown {key}", 400)
            session_manager.set_pref(user.user_id, key, value)
    return await me(request)


# --- диалоги ---

def _conv(request: web.Request) -> Optional[live.Conversation]:
    return live.get(request["user"].user_id, request["profile"], request.match_info["sid"])


async def list_conversations(request: web.Request):
    user = request["user"]
    out = []
    for s, _active in session_manager.list_sessions(user.user_id):
        if not s.messages:
            continue
        conv = live.peek(s.session_id)
        last = s.messages[-1]
        out.append({
            "id": s.session_id, "title": s.preview(), "updated": s.last_activity.isoformat(),
            "count": len(s.messages),
            "source": (last.get("metadata") or {}).get("source", "telegram"),
            "running": bool(conv and conv.state == "running") or s.session_id in busy.telegram_busy,
        })
    return _json(out)


async def published_list(request: web.Request):
    return _json(publish.list_for(request["user"].user_id))


async def published_revoke(request: web.Request):
    if not publish.revoke(request["user"].user_id, request.match_info["token"]):
        return _err("not found", 404)
    return _json({"ok": True})


# --- файлы диалога (панель «Файлы» в вебе) ---

def _conversation_files(request: web.Request) -> Optional[dict]:
    """{путь: время сообщения} — файлы, которые ходы этого диалога создали или изменили
    (meta.files сообщений, и из веба, и из Telegram). None — диалога нет или он чужой."""
    session = session_manager.load_session(request["user"].user_id, request.match_info["sid"])
    if session is None:
        return None
    out = {}
    for m in session.messages:
        for f in (m.get("metadata") or {}).get("files") or []:
            out[f] = m.get("timestamp") or ""
    return out


def _owned_file(request: web.Request, raw: str) -> Optional[Path]:
    """Путь из списка файлов диалога, обычный файл и (у гостя) в его папке."""
    files = _conversation_files(request)
    if not files or raw not in files:
        return None
    path, profile = Path(raw), request["profile"]
    if not profile.is_owner and not profile.contains(path):
        return None
    return path if path.is_file() and not path.is_symlink() else None


async def conversation_files(request: web.Request):
    files = _conversation_files(request)
    if files is None:
        return _err("not found", 404)
    profile = request["profile"]
    published = {e["src"]: e for e in publish.list_for(request["user"].user_id)}
    items = []
    for raw in files:
        path = Path(raw)
        if not profile.is_owner and not profile.contains(path):
            continue
        try:
            st = path.lstat()
        except OSError:
            continue  # удалён — из панели пропадает
        if not path.is_file() or path.is_symlink():
            continue
        try:
            rel = str(path.relative_to(profile.workspace_dir))
        except ValueError:
            rel = raw
        pub = published.get(str(path.resolve()) if profile.is_owner else raw)
        items.append({"path": raw, "name": path.name, "rel": rel, "size": st.st_size, "mtime": st.st_mtime,
                      "url": pub and pub["url"], "token": pub and pub["token"]})
    items.sort(key=lambda x: -x["mtime"])
    return _json({"files": items})


async def conversation_file_delete(request: web.Request):
    path = _owned_file(request, request.query.get("path", ""))
    if path is None:
        return _err("Такого файла в этом диалоге нет", 404)
    try:
        await asyncio.to_thread(delete_file_as, request["profile"], path)
    except Exception as e:
        logger.warning(f"Web: delete {path} failed: {e}")
        return _err("Не получилось удалить файл", 500)
    logger.info(f"Web: user {request['user'].user_id} deleted {path}")
    return _json({"ok": True})


async def conversation_file_publish(request: web.Request):
    body = await request.json()
    path = _owned_file(request, str(body.get("path", "")))
    if path is None:
        return _err("Такого файла в этом диалоге нет", 404)
    try:
        r = await asyncio.to_thread(publish.publish, request["user"].user_id, request["profile"], str(path))
    except ValueError as e:
        return _err(str(e), 400)
    return _json(r)


async def search(request: web.Request):
    q = request.query.get("q", "").strip().lower()
    if len(q) < 2:
        return _json([])
    out = []
    for s, _active in session_manager.list_sessions(request["user"].user_id):
        hits = []
        title = s.preview()
        for idx, m in enumerate(s.messages):
            meta = m.get("metadata") or {}
            text = meta.get("text") if m.get("role") == "user" and "text" in meta else m.get("content", "")
            low = (text or "").lower()
            pos = low.find(q)
            if pos < 0:
                continue
            a, b = max(0, pos - 60), min(len(text), pos + len(q) + 80)
            hits.append({"idx": idx, "role": m.get("role"),
                         "snippet": ("…" if a else "") + " ".join(text[a:b].split()) + ("…" if b < len(text) else "")})
            if len(hits) >= 3:
                break
        if hits or q in title.lower():
            out.append({"id": s.session_id, "title": title, "updated": s.last_activity.isoformat(), "hits": hits})
        if len(out) >= 40:
            break
    return _json(out)


async def create_conversation(request: web.Request):
    s = session_manager.create_detached_session(request["user"].user_id)
    return _json({"id": s.session_id})


async def rename_conversation(request: web.Request):
    user = request["user"]
    sid = request.match_info["sid"]
    body = await request.json()
    title = (body.get("title") or "").strip()[:120]
    s = session_manager.load_session(user.user_id, sid)
    if s is None:
        return _err("not found", 404)
    if title:
        s.extra["title"] = title
    else:
        s.extra.pop("title", None)
    session_manager.save_session(s)
    return _json({"ok": True, "title": s.preview()})


async def delete_conversation(request: web.Request):
    user = request["user"]
    sid = request.match_info["sid"]
    conv = live.peek(sid)
    if conv and conv.user_id == user.user_id:
        if conv.state == "running":
            return _err("Сначала останови генерацию", 409)
        await conv.close()
    if sid in busy.telegram_busy:
        return _err("Диалог сейчас отвечает в Telegram", 409)
    if not session_manager.delete_session(user.user_id, sid):
        return _err("not found", 404)
    live._convs.pop(sid, None)
    return _json({"ok": True})


async def events(request: web.Request):
    conv = _conv(request)
    if conv is None:
        return _err("not found", 404)
    resp = web.StreamResponse(headers={
        "Content-Type": "text/event-stream", "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no", **SECURITY_HEADERS})
    await resp.prepare(request)
    q: asyncio.Queue = asyncio.Queue()
    conv.subscribers.add(q)
    try:
        await resp.write(f"data: {json.dumps(conv.snapshot(), ensure_ascii=False)}\n\n".encode())
        while True:
            try:
                ev = await asyncio.wait_for(q.get(), 20)
            except asyncio.TimeoutError:
                await resp.write(b": ping\n\n")
                continue
            if ev is None:
                break
            await resp.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode())
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        conv.subscribers.discard(q)
    return resp


async def send_message(request: web.Request):
    conv = _conv(request)
    if conv is None:
        return _err("not found", 404)
    body = await request.json()
    text = str(body.get("text", ""))[:100_000]
    attachments = [a for a in body.get("attachments", []) if isinstance(a, dict) and a.get("rel")]
    try:
        msg = await conv.send(text, attachments[:20])
    except live.Busy as e:
        return _err(str(e), 409)
    except ValueError as e:
        return _err(str(e), 400)
    return _json({"ok": True, "message": msg})


async def stop(request: web.Request):
    conv = _conv(request)
    if conv is None:
        return _err("not found", 404)
    await conv.stop()
    return _json({"ok": True})


async def resolve(request: web.Request):
    conv = _conv(request)
    if conv is None:
        return _err("not found", 404)
    body = await request.json()
    rid = body.get("id")
    item = conv.pending.get(rid)
    if item is None:
        return _err("Запрос уже обработан", 410)
    value = body.get("value")
    if item["kind"] == "permission":
        if value not in ("once", "session", "always", "deny"):
            return _err("bad value", 400)
    else:  # question: {вопрос: ответ} или null — отказаться отвечать
        if value is not None and not (isinstance(value, dict) and all(
                isinstance(k, str) and isinstance(v, str) for k, v in value.items())):
            return _err("bad value", 400)
    conv.resolve(rid, value)
    return _json({"ok": True})


# --- файлы ---

_SAFE_NAME = re.compile(r"[^\w.\- ()\[\]]+", re.UNICODE)


def _safe_name(name: str) -> str:
    name = _SAFE_NAME.sub("_", Path(name or "").name).strip(" ._") or "file"
    if len(name) > 100:
        stem, dot, ext = name.rpartition(".")
        name = (stem[:90] + dot + ext[:9]) if dot else name[:100]
    return name


async def upload(request: web.Request):
    user, profile = request["user"], request["profile"]
    reader = await request.multipart()
    field = await reader.next()
    if field is None or field.name != "file":
        return _err("no file", 400)
    name = _safe_name(field.filename)
    tmp_dir = settings.media_dir / "web" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp = tmp_dir / name
    size = 0
    with open(tmp, "wb") as f:
        while chunk := await field.read_chunk(256 * 1024):
            size += len(chunk)
            if size > settings.max_upload_bytes:
                f.close()
                tmp.unlink(missing_ok=True)
                return _err(f"Файл больше {settings.max_upload_mb} МБ", 413)
            f.write(chunk)
    is_image = Path(name).suffix.lower() in INLINE_IMAGES
    if is_image:
        await asyncio.to_thread(resize_image_if_needed, tmp)
    # не затирать одноимённый файл, если он уже лежит в папке
    base = profile.workspace_dir / f"user_{user.user_id}" if profile.is_owner else profile.workspace_dir
    if (base / name).exists():
        stem, dot, ext = name.rpartition(".")
        stamp = time.strftime("%H%M%S")
        name = f"{stem}-{stamp}.{ext}" if dot else f"{name}-{stamp}"
        tmp = tmp.rename(tmp_dir / name)
    dest = await asyncio.to_thread(copy_to_workspace, tmp, user.user_id, profile)
    tmp.unlink(missing_ok=True)
    try:
        tmp_dir.rmdir()
    except OSError:
        pass
    if dest is None:
        return _err("Не удалось положить файл в рабочую папку", 500)
    return _json({"name": name, "path": str(dest), "is_image": is_image, "size": size,
                  "rel": str(dest.relative_to(profile.workspace_dir))})


async def transcribe_audio(request: web.Request):
    from src.media import transcribe
    if not transcribe.available():
        return _err("Распознавание голоса не настроено", 501)
    reader = await request.multipart()
    field = await reader.next()
    if field is None or field.name != "audio":
        return _err("no audio", 400)
    data = bytearray()
    while chunk := await field.read_chunk(256 * 1024):
        data += chunk
        if len(data) > transcribe.MAX_BYTES:
            return _err("Запись слишком длинная", 413)
    lang = (request.headers.get("Accept-Language") or "").split(",")[0].strip() or None
    try:
        text = await transcribe.transcribe(bytes(data), field.filename or "voice.webm", lang,
                                           request["user"].user_id)
    except transcribe.TranscribeError as e:
        return _err(str(e), 502)
    return _json({"text": text})


async def download(request: web.Request):
    profile = request["profile"]
    raw = request.query.get("path", "")
    path = Path(raw)
    if not path.is_absolute():
        path = profile.workspace_dir / path
    if not profile.is_owner and not profile.contains(path):
        return _err("forbidden", 403)
    if profile.is_owner and not path.is_file():
        return _err("Файла больше нет", 404)
    ext = path.suffix.lower()
    headers = {"Content-Security-Policy": "default-src 'none'; sandbox", "Cache-Control": "private, max-age=300"}
    if ext in INLINE_IMAGES:
        headers["Content-Type"] = INLINE_IMAGES[ext]
        disposition = "inline"
    else:
        headers["Content-Type"] = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        disposition = "attachment"
        if headers["Content-Type"].startswith("text/") or "html" in headers["Content-Type"] or "svg" in headers["Content-Type"]:
            headers["Content-Type"] = "application/octet-stream"
    from urllib.parse import quote
    headers["Content-Disposition"] = f"{disposition}; filename*=UTF-8''{quote(path.name)}"
    if profile.is_owner:
        return web.FileResponse(path, headers=headers)
    try:  # гость получает файл только своими правами (см. users.read_file_as)
        data = await asyncio.to_thread(read_file_as, profile, path)
    except Exception:
        return _err("Файла больше нет", 404)
    return web.Response(body=data, headers=headers)


# --- PWA и пуши ---

async def service_worker(request: web.Request):
    # из корня приложения, а не /static/: SW управляет только страницами в своём каталоге и ниже
    resp = web.FileResponse(STATIC / "sw.js")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["Content-Type"] = "text/javascript"
    return resp


async def manifest(request: web.Request):
    return web.json_response({
        "name": "Claude", "short_name": "Claude", "start_url": "./", "scope": "./", "display": "standalone",
        "background_color": "#f7f5ef", "theme_color": "#f7f5ef", "lang": "ru",
        "icons": [{"src": "static/icon-192.png", "sizes": "192x192", "type": "image/png"},
                  {"src": "static/icon-512.png", "sizes": "512x512", "type": "image/png"},
                  {"src": "static/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}],
    }, content_type="application/manifest+json")


async def push_key(request: web.Request):
    from src.web import push
    return _json({"key": push.public_key(), "subscribed": push.has_subs(request["user"].user_id)})


async def push_subscribe(request: web.Request):
    from src.web import push
    body = await request.json()
    try:
        if body.get("unsubscribe"):
            push.unsubscribe(request["user"].user_id, str(body.get("endpoint", "")))
        else:
            push.subscribe(request["user"].user_id, body.get("subscription"))
    except ValueError as e:
        return _err(str(e), 400)
    return _json({"ok": True})


async def usage_report(request: web.Request):
    if not request["profile"].is_owner:
        return _err("forbidden", 403)
    from src.ops import usage
    try:
        days = max(1, min(int(request.query.get("days", 30)), 90))
    except ValueError:
        days = 30
    return _json(usage.report(days))


# --- подключения (MCP) ---

async def list_connections(request: web.Request):
    return _json(oauth.status(request["user"].user_id))


async def connect_start(request: web.Request):
    key = request.match_info["provider"]
    if key not in oauth.PROVIDERS:
        return _err("unknown provider", 404)
    try:
        url = await oauth.start(request["user"].user_id, key)
    except Exception as e:
        logger.error(f"OAuth start for {key} failed: {e}", exc_info=True)
        return _err(f"Не удалось начать подключение: {e}", 502)
    return _json({"url": url})


async def connect_remove(request: web.Request):
    key = request.match_info["provider"]
    if key not in oauth.PROVIDERS:
        return _err("unknown provider", 404)
    user_id = request["user"].user_id
    await oauth.disconnect(user_id, key)
    gateway.forget_tools(user_id, key)
    await live.restart_idle(user_id)
    return _json(oauth.status(user_id))


_DONE_PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<meta http-equiv="refresh" content="{delay};url=../../#connections">
<title>{title}</title><body style="font:16px system-ui;padding:40px;text-align:center">
<p>{text}</p><p><a href="../../#connections">Вернуться</a></p></body>"""


async def oauth_callback(request: web.Request):
    q = request.query
    from html import escape
    if q.get("error"):
        text, delay = f"Подключение отменено: {escape(q.get('error_description') or q['error'])}", 4
    else:
        try:
            res = await oauth.finish(q.get("state", ""), q.get("code", ""))
            gateway.forget_tools(res["user_id"], res["provider"])
            await live.restart_idle(res["user_id"])
            text, delay = f"{escape(oauth.PROVIDERS[res['provider']].title)} подключён ✓", 0
        except Exception as e:
            logger.warning(f"OAuth callback failed: {e}")
            text, delay = f"Не получилось: {escape(str(e))}", 6
    # meta refresh, а не 302: новая навигация с нашей же страницы — уже same-site,
    # и браузер пошлёт куку SameSite=Strict; после 302 из чужого сайта — нет
    return web.Response(text=_DONE_PAGE.format(delay=delay, title="Подключение", text=text),
                        content_type="text/html",
                        headers={"Content-Security-Policy": "default-src 'none'", "Cache-Control": "no-store"})


def build_app() -> web.Application:
    app = web.Application(middlewares=[middleware], client_max_size=settings.max_upload_bytes + 1024 * 1024)
    r = app.router
    r.add_get("/", index)
    r.add_static("/static/", STATIC, append_version=False)
    r.add_get("/api/config", config)
    r.add_post("/api/login", login)
    r.add_post("/api/logout", logout)
    r.add_get("/api/me", me)
    r.add_post("/api/prefs", set_prefs)
    r.add_get("/api/conversations", list_conversations)
    r.add_post("/api/conversations", create_conversation)
    r.add_patch("/api/conversations/{sid}", rename_conversation)
    r.add_delete("/api/conversations/{sid}", delete_conversation)
    r.add_get("/api/conversations/{sid}/events", events)
    r.add_post("/api/conversations/{sid}/messages", send_message)
    r.add_post("/api/conversations/{sid}/stop", stop)
    r.add_post("/api/conversations/{sid}/resolve", resolve)
    r.add_post("/api/upload", upload)
    r.add_get("/api/file", download)
    r.add_get("/api/conversations/{sid}/files", conversation_files)
    r.add_delete("/api/conversations/{sid}/files", conversation_file_delete)
    r.add_post("/api/conversations/{sid}/files/publish", conversation_file_publish)
    r.add_get("/api/usage", usage_report)
    r.add_get("/api/search", search)
    r.add_get("/pub/{token}", publish.serve)
    r.add_get("/api/published", published_list)
    r.add_delete("/api/published/{token}", published_revoke)
    r.add_post("/api/transcribe", transcribe_audio)
    r.add_get("/sw.js", service_worker)
    r.add_get("/manifest.webmanifest", manifest)
    r.add_get("/api/push/key", push_key)
    r.add_post("/api/push/subscribe", push_subscribe)
    r.add_get("/api/connections", list_connections)
    r.add_post("/api/connections/{provider}/start", connect_start)
    r.add_post("/api/connections/{provider}/disconnect", connect_remove)
    r.add_get("/oauth/{provider}/callback", oauth_callback)
    r.add_route("*", "/mcp/{provider}", gateway.handle)
    return app


_runner: Optional[web.AppRunner] = None


async def start() -> None:
    global _runner
    _runner = web.AppRunner(build_app(), access_log=None, shutdown_timeout=3)
    await _runner.setup()
    await web.TCPSite(_runner, settings.web_host, settings.web_port).start()
    logger.info(f"Web UI on http://{settings.web_host}:{settings.web_port} → {settings.web_public_url}")


async def stop_server() -> None:
    for conv in live._convs.values():  # закрыть SSE, иначе cleanup ждёт клиентов
        for q in list(conv.subscribers):
            q.put_nowait(None)
    await live.shutdown()
    await gateway.shutdown()
    if _runner is not None:
        await _runner.cleanup()

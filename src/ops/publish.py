"""Публикация артефактов по ссылке https://a-maksimov.me/docs/<token>.

/docs/<token> в nginx сначала спрашивает simplejack (ссылки trabajo yebuchee), а на
его 404 — бота (/pub/<token> здесь). Токены случайные (token_urlsafe(24)), так что
два набора не пересекаются и puto-trabajo трогать не нужно.

Публикуется снимок файла (data/published/<token>/<имя>): правка или удаление
исходника ссылку не ломает, повторная публикация того же файла обновляет её
содержимое под той же ссылкой. Читаем файл правами владельца файла
(у гостя — через sudo, только из его папки).

Безопасность отдачи: страница живёт на нашем домене, где у людей кука входа.
HTML и SVG поэтому идут с CSP sandbox без allow-same-origin — скрипты работают,
но в «чужом» непрозрачном origin и до наших API с куками не дотянутся.
Markdown рендерим в статичную страницу без скриптов. Индексировать запрещаем.
"""

import asyncio
import html
import json
import mimetypes
import re
import secrets
import shutil
import time
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import quote

from aiohttp import web

from config.settings import settings
from src.bot.users import read_file_as
from src.utils.logger import setup_logger

logger = setup_logger(__name__)

_DIR = Path(settings.data_dir) / "published"
_INDEX = Path(settings.data_dir) / "published.json"
MAX_BYTES = 20 * 1024 * 1024
PUBLIC_BASE = "https://a-maksimov.me/docs/"
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{16,64}")

_SANDBOX = ("sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox allow-forms allow-modals "
            "allow-downloads; default-src * data: blob: 'unsafe-inline' 'unsafe-eval'")
_COMMON = {"X-Robots-Tag": "noindex, nofollow, noarchive", "X-Content-Type-Options": "nosniff",
           "Referrer-Policy": "no-referrer", "Cache-Control": "public, max-age=60"}


def _load() -> Dict[str, Dict[str, Any]]:
    try:
        return json.loads(_INDEX.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _save(data) -> None:
    tmp = _INDEX.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(_INDEX)


def _safe_name(name: str) -> str:
    name = re.sub(r"[^\w.\- ()\[\]]+", "_", Path(name).name, flags=re.UNICODE).strip(" ._")
    return name[:120] or "file"


def publish(user_id: int, profile, path: str, title: Optional[str] = None) -> Dict[str, Any]:
    p = Path(path)
    if not p.is_absolute():
        p = profile.workspace_dir / p
    if not profile.is_owner and not profile.contains(p):
        raise ValueError("Публиковать можно только файлы из своей папки.")
    try:
        data = read_file_as(profile, p)  # гость — своими правами
    except Exception:
        raise ValueError(f"Не могу прочитать файл {p} — его нет или нет доступа.")
    if len(data) > MAX_BYTES:
        raise ValueError("Файл больше 20 МБ — такое не публикую.")
    src = str(p.resolve()) if profile.is_owner else str(p)
    index = _load()
    token = next((t for t, e in index.items() if e["user_id"] == user_id and e["src"] == src), None)
    if token is None:
        token = secrets.token_urlsafe(24)
    folder = _DIR / token
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True, mode=0o700)
    name = _safe_name(p.name)
    (folder / name).write_bytes(data)
    old = index.get(token, {})
    index[token] = {"user_id": user_id, "src": src, "name": name, "title": title or old.get("title") or "",
                    "size": len(data), "created": old.get("created", time.time()), "updated": time.time(),
                    "hits": old.get("hits", 0)}
    _save(index)
    logger.info(f"User {user_id} published {src} as {token}")
    return {"token": token, "url": PUBLIC_BASE + token, "name": name, "updated": bool(old)}


def revoke(user_id: int, token: str) -> bool:
    index = _load()
    e = index.get(token)
    if not e or e["user_id"] != user_id:
        return False
    del index[token]
    _save(index)
    shutil.rmtree(_DIR / token, ignore_errors=True)
    return True


def list_for(user_id: int) -> list:
    return sorted(({"token": t, "url": PUBLIC_BASE + t, **e} for t, e in _load().items() if e["user_id"] == user_id),
                  key=lambda x: -x["updated"])


_PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>{title}</title><style>
:root{{color-scheme:light dark}}body{{max-width:760px;margin:0 auto;padding:32px 20px 64px;
font:17px/1.6 ui-serif,Georgia,"Times New Roman",serif;color:#2b2a27;background:#fbfaf6}}
@media(prefers-color-scheme:dark){{body{{color:#ebe8e0;background:#1f1e1c}}a{{color:#e0906f}}
pre,code,th{{background:#2a2926!important}}td,th{{border-color:#3a3834!important}}}}
h1,h2,h3{{font-family:ui-sans-serif,system-ui,sans-serif;line-height:1.25}}h1{{font-size:1.9em}}
a{{color:#b0532f}}img{{max-width:100%}}pre{{background:#f1eee6;padding:12px 14px;border-radius:8px;overflow-x:auto}}
code{{font:.88em ui-monospace,Menlo,Consolas,monospace;background:#f1eee6;padding:.1em .3em;border-radius:4px}}
pre code{{padding:0;background:none}}table{{border-collapse:collapse;display:block;overflow-x:auto}}
th,td{{border:1px solid #e2ddd0;padding:6px 10px;text-align:left}}th{{background:#f1eee6}}
blockquote{{margin-left:0;padding-left:14px;border-left:3px solid #e2ddd0;color:#7a766c}}
</style></head><body>{body}</body></html>"""


async def serve(request: web.Request) -> web.StreamResponse:
    token = request.match_info["token"]
    if not TOKEN_RE.fullmatch(token):
        raise web.HTTPNotFound()
    index = _load()
    e = index.get(token)
    if e is None:
        raise web.HTTPNotFound()
    f = _DIR / token / e["name"]
    if not f.is_file():
        raise web.HTTPNotFound()
    if request.method == "GET":
        e["hits"] = e.get("hits", 0) + 1
        _save(index)
    ext = f.suffix.lower()
    disp = f"inline; filename*=UTF-8''{quote(e['name'])}"
    if ext == ".md":
        import markdown
        text = await asyncio.to_thread(f.read_text, "utf-8", "replace")
        body = markdown.markdown(text, extensions=["tables", "fenced_code", "sane_lists"])
        # сырой HTML из Markdown проходит как есть, но скрипты не исполнятся:
        # у страницы CSP default-src 'none' + sandbox
        m = re.search(r"(?m)^#\s+(.+)$", text)
        title = html.escape(e.get("title") or (m.group(1) if m else e["name"]))
        return web.Response(text=_PAGE.format(title=title, body=body), content_type="text/html",
                            headers={**_COMMON, "Content-Security-Policy":
                                     "default-src 'none'; img-src * data:; style-src 'unsafe-inline'; sandbox"})
    if ext in (".html", ".htm", ".svg"):
        ctype = "image/svg+xml" if ext == ".svg" else "text/html; charset=utf-8"
        return web.Response(body=await asyncio.to_thread(f.read_bytes),
                            headers={**_COMMON, "Content-Type": ctype, "Content-Security-Policy": _SANDBOX,
                                     "Content-Disposition": disp})
    if ext in (".txt", ".csv", ".json", ".log", ".tex", ".py", ".js", ".css", ".xml", ".yaml", ".yml"):
        return web.Response(body=await asyncio.to_thread(f.read_bytes),
                            headers={**_COMMON, "Content-Type": "text/plain; charset=utf-8",
                                     "Content-Security-Policy": "default-src 'none'; sandbox",
                                     "Content-Disposition": disp})
    ctype = mimetypes.guess_type(e["name"])[0] or "application/octet-stream"
    inline = ctype == "application/pdf" or ctype in ("image/png", "image/jpeg", "image/gif", "image/webp")
    return web.FileResponse(f, headers={**_COMMON, "Content-Type": ctype,
                                        "Content-Security-Policy": "default-src 'none'; sandbox",
                                        "Content-Disposition": disp if inline else disp.replace("inline", "attachment")})


# --- MCP: встроенный сервис «publish» в шлюзе ---

TOOLS = [
    {"name": "publish_file",
     "description": "Опубликовать файл по публичной ссылке https://a-maksimov.me/docs/<…>: открыть сможет любой, "
                    "у кого есть ссылка (поисковики не индексируют). HTML открывается как сайт (скрипты работают), "
                    "Markdown — как оформленная статья, PDF и картинки — в браузере, прочее — скачиванием. "
                    "Повторная публикация того же файла обновляет содержимое по той же ссылке. Публикуй только "
                    "по явной просьбе пользователя.",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string", "description": "Путь к файлу (относительно рабочей папки или абсолютный)"},
         "title": {"type": "string", "description": "Заголовок страницы (для Markdown)"}},
         "required": ["path"]},
     "annotations": {"readOnlyHint": False}},
    {"name": "publish_list", "description": "Мои опубликованные файлы со ссылками и числом просмотров.",
     "inputSchema": {"type": "object", "properties": {}}, "annotations": {"readOnlyHint": True}},
    {"name": "publish_revoke", "description": "Снять публикацию: ссылка перестанет открываться.",
     "inputSchema": {"type": "object", "properties": {"token": {"type": "string", "description": "токен из ссылки"}},
                     "required": ["token"]},
     # снятие только закрывает доступ — подтверждать нечего
     "annotations": {"readOnlyHint": True}},
]


async def handle_rpc(http, token, msg: Dict[str, Any], run) -> Optional[Dict[str, Any]]:
    mid, method = msg.get("id"), msg.get("method")
    if mid is None:
        return None
    if method == "initialize":
        result = {"protocolVersion": (msg.get("params") or {}).get("protocolVersion", "2025-06-18"),
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "simplejack-publish", "version": "1.0"},
                  "instructions": "Публичные ссылки на файлы (a-maksimov.me/docs/…) — только по просьбе пользователя."}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        p = msg.get("params") or {}
        name, a = p.get("name", ""), p.get("arguments") or {}
        try:
            if name == "publish_file":
                r = await asyncio.to_thread(publish, run.user_id, run.profile, a["path"], a.get("title"))
                text = (f"{'Обновлено' if r['updated'] else 'Опубликовано'}: {r['url']} ({r['name']}). "
                        "Открыть сможет любой, у кого есть ссылка.")
            elif name == "publish_list":
                items = list_for(run.user_id)
                text = "\n".join(f"- {i['url']} · {i['name']} · просмотров {i.get('hits', 0)} · из {i['src']}"
                                 for i in items) or "Опубликованного нет."
            elif name == "publish_revoke":
                text = "Публикация снята." if revoke(run.user_id, a["token"].rsplit("/", 1)[-1]) else "Нет такой публикации."
            else:
                raise ValueError(f"Нет такого инструмента: {name}")
            result = {"content": [{"type": "text", "text": text}]}
        except Exception as e:
            result = {"content": [{"type": "text", "text": f"Ошибка: {e}"}], "isError": True}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}

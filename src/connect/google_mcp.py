"""MCP-сервер Google Drive / Docs / Sheets, встроенный в шлюз (без отдельного процесса).

Удалённого MCP с OAuth у Google для Workspace нет, а локальный сервер в каждом
процессе Claude — лишние 50–100 МБ на 2.6 ГБ RAM. Здесь — тонкая обёртка над REST
API токеном пользователя; шлюз (gateway.py) сам подставляет и обновляет токен и
по readOnlyHint решает, что требует подтверждения.

Удаления и смены доступа нет нарочно: Claude не должен мочь стереть или
расшарить семейные файлы. Удалить можно руками в Google.
"""

import json
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import aiohttp

DRIVE = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3"
DOCS = "https://docs.googleapis.com/v1/documents"
SHEETS = "https://sheets.googleapis.com/v4/spreadsheets"
MAX_TEXT = 60_000

MIME = {
    "doc": "application/vnd.google-apps.document",
    "sheet": "application/vnd.google-apps.spreadsheet",
    "slides": "application/vnd.google-apps.presentation",
    "folder": "application/vnd.google-apps.folder",
    "pdf": "application/pdf",
}
FILE_FIELDS = "id,name,mimeType,modifiedTime,webViewLink,parents,size,owners(displayName)"


class TokenRejected(Exception):
    """Google ответил 401 — шлюз обновит токен и повторит."""


class ApiError(Exception):
    pass


def _s(desc: str) -> Dict[str, Any]:
    return {"type": "string", "description": desc}


_VALUES = {"type": "array", "description": "Строки таблицы: массив массивов значений. "
           "Формулы можно писать как в Google Таблицах (=SUM(A1:A3)).",
           "items": {"type": "array", "items": {}}}

TOOLS: List[Dict[str, Any]] = [
    {"name": "drive_search", "read": True,
     "description": "Найти файлы на Google Диске пользователя по тексту (в названии и содержимом). "
                    "Без query — последние изменённые. Возвращает id, тип, ссылку.",
     "props": {"query": _s("Что искать; можно пусто"),
               "kind": {"type": "string", "enum": ["any", "doc", "sheet", "slides", "folder", "pdf"],
                        "description": "Тип файла"},
               "folder_id": _s("Искать только в этой папке"),
               "limit": {"type": "integer", "description": "Сколько вернуть, по умолчанию 20, максимум 100"}},
     "required": []},
    {"name": "drive_read", "read": True,
     "description": "Прочитать файл с Диска: документ — как Markdown, таблицу — значения всех листов, "
                    "презентацию — текст, обычный текстовый файл — содержимое; папку — список файлов в ней.",
     "props": {"file_id": _s("id файла из drive_search или из ссылки")}, "required": ["file_id"]},
    {"name": "sheets_info", "read": True,
     "description": "Листы таблицы и их размеры — перед чтением/записью диапазонов.",
     "props": {"spreadsheet_id": _s("id таблицы")}, "required": ["spreadsheet_id"]},
    {"name": "sheets_read", "read": True,
     "description": "Значения диапазона таблицы в A1-нотации, например 'Лист1!A1:D50' или просто 'Лист1'.",
     "props": {"spreadsheet_id": _s("id таблицы"), "range": _s("Диапазон")},
     "required": ["spreadsheet_id", "range"]},
    {"name": "docs_create", "read": False,
     "description": "Создать Google Документ. Текст — Markdown (заголовки, списки, жирный, таблицы сохранятся).",
     "props": {"title": _s("Название"), "markdown": _s("Содержимое в Markdown"),
               "folder_id": _s("Папка; по умолчанию — корень Диска")},
     "required": ["title"]},
    {"name": "docs_append", "read": False,
     "description": "Дописать текст в конец Google Документа (простой текст, переносы строк сохраняются).",
     "props": {"document_id": _s("id документа"), "text": _s("Что дописать")},
     "required": ["document_id", "text"]},
    {"name": "docs_replace", "read": False,
     "description": "Заменить все вхождения фразы в Google Документе.",
     "props": {"document_id": _s("id документа"), "find": _s("Что найти"), "replace": _s("На что заменить"),
               "match_case": {"type": "boolean", "description": "Учитывать регистр (по умолчанию да)"}},
     "required": ["document_id", "find", "replace"]},
    {"name": "sheets_create", "read": False,
     "description": "Создать Google Таблицу, при желании сразу с данными на первом листе.",
     "props": {"title": _s("Название"), "values": _VALUES, "folder_id": _s("Папка; по умолчанию — корень")},
     "required": ["title"]},
    {"name": "sheets_write", "read": False,
     "description": "Записать значения в диапазон таблицы (перезаписывает ячейки), например 'Лист1!A1'.",
     "props": {"spreadsheet_id": _s("id таблицы"), "range": _s("С какой ячейки/диапазон"), "values": _VALUES},
     "required": ["spreadsheet_id", "range", "values"]},
    {"name": "sheets_append", "read": False,
     "description": "Добавить строки в конец данных на листе (после последней заполненной строки).",
     "props": {"spreadsheet_id": _s("id таблицы"), "range": _s("Лист или диапазон таблицы, например 'Лист1'"),
               "values": _VALUES},
     "required": ["spreadsheet_id", "range", "values"]},
    {"name": "drive_create_folder", "read": False,
     "description": "Создать папку на Диске.",
     "props": {"name": _s("Название"), "parent_id": _s("Родительская папка; по умолчанию — корень")},
     "required": ["name"]},
    {"name": "drive_rename_move", "read": False,
     "description": "Переименовать файл/папку и/или переместить в другую папку.",
     "props": {"file_id": _s("id файла"), "new_name": _s("Новое имя"), "move_to_folder_id": _s("Куда переместить")},
     "required": ["file_id"]},
]


def tools_list() -> List[Dict[str, Any]]:
    from src.connect import google_more
    return [{
        "name": t["name"], "description": t["description"],
        "inputSchema": {"type": "object", "properties": t["props"], "required": t["required"]},
        "annotations": {"readOnlyHint": t["read"], "destructiveHint": False, "openWorldHint": True},
    } for t in TOOLS + google_more.TOOLS]


class Api:
    def __init__(self, http: aiohttp.ClientSession, token: str):
        self.http = http
        self.h = {"Authorization": f"Bearer {token}"}

    async def req(self, method: str, url: str, *, json_body=None, data=None, headers=None,
                  params=None, raw: bool = False):
        async with self.http.request(method, url, json=json_body, data=data, params=params,
                                     headers={**self.h, **(headers or {})}) as r:
            if r.status == 401:
                raise TokenRejected()
            body = await r.read()
            if r.status >= 300:
                try:
                    msg = json.loads(body).get("error", {}).get("message", "")
                except Exception:
                    msg = body[:300].decode("utf-8", "replace")
                raise ApiError(f"Google API {r.status}: {msg}")
            if raw:
                return body, r.headers.get("Content-Type", "")
            return json.loads(body) if body else {}


def _clip(text: str) -> str:
    if len(text) <= MAX_TEXT:
        return text
    return text[:MAX_TEXT] + f"\n\n…(обрезано: показано {MAX_TEXT} из {len(text)} символов)"


def _table(values: List[List[Any]]) -> str:
    return "\n".join("\t".join(str(c) for c in row) for row in values) or "(пусто)"


def _file_line(f: Dict[str, Any]) -> str:
    kind = {v: k for k, v in MIME.items()}.get(f.get("mimeType"), f.get("mimeType", ""))
    return (f"- {f.get('name')} [{kind}] id={f.get('id')} изменён {f.get('modifiedTime', '')[:16]}"
            f" {f.get('webViewLink', '')}")


async def _move(api: Api, file_id: str, folder_id: Optional[str]) -> None:
    if not folder_id:
        return
    meta = await api.req("GET", f"{DRIVE}/files/{file_id}", params={"fields": "parents", "supportsAllDrives": "true"})
    await api.req("PATCH", f"{DRIVE}/files/{file_id}", json_body={}, params={
        "addParents": folder_id, "removeParents": ",".join(meta.get("parents", [])), "supportsAllDrives": "true"})


async def call(api: Api, name: str, a: Dict[str, Any]) -> str:
    if name == "drive_search":
        q = ["trashed = false"]
        if a.get("query"):
            text = a["query"].replace("\\", "\\\\").replace("'", "\\'")
            q.append(f"(name contains '{text}' or fullText contains '{text}')")
        if a.get("kind") and a["kind"] != "any":
            q.append(f"mimeType = '{MIME[a['kind']]}'")
        if a.get("folder_id"):
            q.append(f"'{a['folder_id'].replace(chr(39), '')}' in parents")
        params = {"q": " and ".join(q), "fields": f"files({FILE_FIELDS})", "supportsAllDrives": "true",
                  "includeItemsFromAllDrives": "true", "pageSize": str(max(1, min(int(a.get("limit") or 20), 100)))}
        if not a.get("query"):
            params["orderBy"] = "modifiedTime desc"
        files = (await api.req("GET", f"{DRIVE}/files", params=params)).get("files", [])
        return "\n".join(_file_line(f) for f in files) or "Ничего не нашлось."

    if name == "drive_read":
        fid = a["file_id"]
        f = await api.req("GET", f"{DRIVE}/files/{fid}", params={"fields": FILE_FIELDS, "supportsAllDrives": "true"})
        mime = f.get("mimeType", "")
        head = f"# {f.get('name')}\n{f.get('webViewLink', '')}\n\n"
        if mime == MIME["doc"]:
            try:
                body, _ = await api.req("GET", f"{DRIVE}/files/{fid}/export", params={"mimeType": "text/markdown"}, raw=True)
            except ApiError:
                body, _ = await api.req("GET", f"{DRIVE}/files/{fid}/export", params={"mimeType": "text/plain"}, raw=True)
            return _clip(head + body.decode("utf-8", "replace"))
        if mime == MIME["sheet"]:
            info = await api.req("GET", f"{SHEETS}/{fid}", params={"fields": "sheets.properties.title"})
            titles = [s["properties"]["title"] for s in info.get("sheets", [])][:10]
            res = await api.req("GET", f"{SHEETS}/{fid}/values:batchGet",
                                params=[("ranges", f"'{t}'") for t in titles])
            parts = [f"## {t}\n{_table(vr.get('values', []))}"
                     for t, vr in zip(titles, res.get("valueRanges", []))]
            return _clip(head + "\n\n".join(parts))
        if mime == MIME["slides"]:
            body, _ = await api.req("GET", f"{DRIVE}/files/{fid}/export", params={"mimeType": "text/plain"}, raw=True)
            return _clip(head + body.decode("utf-8", "replace"))
        if mime == MIME["folder"]:
            files = (await api.req("GET", f"{DRIVE}/files", params={
                "q": f"'{fid}' in parents and trashed = false", "fields": f"files({FILE_FIELDS})",
                "pageSize": "100", "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"})).get("files", [])
            return head + ("\n".join(_file_line(x) for x in files) or "Папка пуста.")
        size = int(f.get("size") or 0)
        if (mime.startswith("text/") or mime in ("application/json", "application/xml")) and size <= 2_000_000:
            body, _ = await api.req("GET", f"{DRIVE}/files/{fid}", params={"alt": "media"}, raw=True)
            return _clip(head + body.decode("utf-8", "replace"))
        return head + f"Тип {mime}, {size} байт — его содержимое отсюда не прочитать, только ссылка выше."

    if name == "sheets_info":
        info = await api.req("GET", f"{SHEETS}/{a['spreadsheet_id']}",
                             params={"fields": "properties.title,spreadsheetUrl,sheets.properties(title,gridProperties)"})
        lines = [f"# {info['properties']['title']}", info.get("spreadsheetUrl", "")]
        for s in info.get("sheets", []):
            p = s["properties"]
            g = p.get("gridProperties", {})
            lines.append(f"- {p['title']}: {g.get('rowCount')} строк × {g.get('columnCount')} столбцов")
        return "\n".join(lines)

    if name == "sheets_read":
        res = await api.req("GET", f"{SHEETS}/{a['spreadsheet_id']}/values/{quote(a['range'], safe='')}")
        return _clip(f"{res.get('range', a['range'])}\n{_table(res.get('values', []))}")

    if name == "docs_create":
        meta = {"name": a["title"], "mimeType": MIME["doc"]}
        if a.get("folder_id"):
            meta["parents"] = [a["folder_id"]]
        # multipart/related: метаданные + Markdown; Drive сам сконвертирует его в Документ
        mp = aiohttp.MultipartWriter("related")
        mp.append_json(meta)
        mp.append((a.get("markdown") or "").encode(), {"Content-Type": "text/markdown; charset=UTF-8"})
        f = await api.req("POST", f"{UPLOAD}/files", data=mp, params={
            "uploadType": "multipart", "fields": "id,name,webViewLink", "supportsAllDrives": "true"})
        return f"Создан документ «{f['name']}» id={f['id']} {f.get('webViewLink', '')}"

    if name == "docs_append":
        did = a["document_id"]
        doc = await api.req("GET", f"{DOCS}/{did}", params={"fields": "body.content(endIndex)"})
        end = doc["body"]["content"][-1]["endIndex"] - 1
        text = a["text"] if a["text"].startswith("\n") else "\n" + a["text"]
        await api.req("POST", f"{DOCS}/{did}:batchUpdate", json_body={"requests": [
            {"insertText": {"location": {"index": end}, "text": text}}]})
        return f"Дописано {len(a['text'])} символов в конец документа."

    if name == "docs_replace":
        res = await api.req("POST", f"{DOCS}/{a['document_id']}:batchUpdate", json_body={"requests": [
            {"replaceAllText": {"containsText": {"text": a["find"], "matchCase": a.get("match_case", True)},
                                "replaceText": a["replace"]}}]})
        n = (res.get("replies") or [{}])[0].get("replaceAllText", {}).get("occurrencesChanged", 0)
        return f"Заменено вхождений: {n}."

    if name == "sheets_create":
        sh = await api.req("POST", SHEETS, json_body={"properties": {"title": a["title"]}})
        sid = sh["spreadsheetId"]
        if a.get("values"):
            first = sh["sheets"][0]["properties"]["title"]
            await api.req("PUT", f"{SHEETS}/{sid}/values/{quote(first + '!A1', safe='')}",
                          params={"valueInputOption": "USER_ENTERED"}, json_body={"values": a["values"]})
        await _move(api, sid, a.get("folder_id"))
        return f"Создана таблица «{a['title']}» id={sid} {sh.get('spreadsheetUrl', '')}"

    if name == "sheets_write":
        res = await api.req("PUT", f"{SHEETS}/{a['spreadsheet_id']}/values/{quote(a['range'], safe='')}",
                            params={"valueInputOption": "USER_ENTERED"}, json_body={"values": a["values"]})
        return f"Записано в {res.get('updatedRange')}: {res.get('updatedCells', 0)} ячеек."

    if name == "sheets_append":
        res = await api.req("POST", f"{SHEETS}/{a['spreadsheet_id']}/values/{quote(a['range'], safe='')}:append",
                            params={"valueInputOption": "USER_ENTERED", "insertDataOption": "INSERT_ROWS"},
                            json_body={"values": a["values"]})
        u = res.get("updates", {})
        return f"Добавлено строк: {u.get('updatedRows', 0)} ({u.get('updatedRange', '')})."

    if name == "drive_create_folder":
        meta = {"name": a["name"], "mimeType": MIME["folder"]}
        if a.get("parent_id"):
            meta["parents"] = [a["parent_id"]]
        f = await api.req("POST", f"{DRIVE}/files", json_body=meta,
                          params={"fields": "id,name,webViewLink", "supportsAllDrives": "true"})
        return f"Создана папка «{f['name']}» id={f['id']} {f.get('webViewLink', '')}"

    if name == "drive_rename_move":
        if a.get("new_name"):
            await api.req("PATCH", f"{DRIVE}/files/{a['file_id']}", json_body={"name": a["new_name"]},
                          params={"supportsAllDrives": "true"})
        await _move(api, a["file_id"], a.get("move_to_folder_id"))
        return "Готово."

    if name.startswith(("calendar_", "gmail_")):
        from src.connect import google_more
        return await google_more.call(api, name, a, _clip)
    raise ApiError(f"Нет такого инструмента: {name}")


async def handle_rpc(http: aiohttp.ClientSession, token: str, msg: Dict[str, Any],
                     granted: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Один JSON-RPC запрос MCP → ответ (None для уведомлений). TokenRejected пробрасывается."""
    mid, method = msg.get("id"), msg.get("method")
    if mid is None:
        return None
    if method == "initialize":
        result = {"protocolVersion": (msg.get("params") or {}).get("protocolVersion", "2025-06-18"),
                  "capabilities": {"tools": {}},
                  "serverInfo": {"name": "simplejack-google", "version": "1.0"},
                  "instructions": "Google пользователя: Диск, Документы, Таблицы, Календарь, Gmail. Файлы — сначала "
                                  "drive_search, потом по id. Удалять и расшаривать файлы нельзя; письма — "
                                  "только черновики, отправляет сам пользователь."}
    elif method == "tools/list":
        result = {"tools": tools_list()}
    elif method == "tools/call":
        p = msg.get("params") or {}
        tool = p.get("name", "")
        from src.connect import google_more
        need = google_more.SCOPE_NEED.get(tool.split("_", 1)[0])
        if need and granted is not None and need not in granted.split():
            return {"jsonrpc": "2.0", "id": mid, "result": {"isError": True, "content": [{"type": "text", "text":
                    "Google подключён без доступа к Календарю и Почте. Попроси пользователя переподключить "
                    "Google на странице «Подключения» и разрешить новые доступы."}]}}
        try:
            text = await call(Api(http, token), tool, p.get("arguments") or {})
            result = {"content": [{"type": "text", "text": text}]}
        except TokenRejected:
            raise
        except (ApiError, KeyError, ValueError, TypeError) as e:
            result = {"content": [{"type": "text", "text": f"Ошибка: {e}"}], "isError": True}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}

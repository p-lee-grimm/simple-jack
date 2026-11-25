"""Google Календарь и Gmail для встроенного MCP-сервера (см. google_mcp.py).

Почта — только искать, читать и готовить черновики: отправляет человек сам.
Календарь — смотреть, создавать, менять и удалять события (запись — через
подтверждение шлюза). Время — в поясе самого календаря Google.
"""

import base64
import html
import re
from datetime import datetime, timedelta
from email.message import EmailMessage
from typing import Any, Dict
from urllib.parse import quote
from zoneinfo import ZoneInfo

CAL = "https://www.googleapis.com/calendar/v3"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
# какой scope нужен инструментам с этим префиксом
SCOPE_NEED = {"calendar": "https://www.googleapis.com/auth/calendar",
              "gmail": "https://www.googleapis.com/auth/gmail.readonly"}


def _s(d):
    return {"type": "string", "description": d}


_CAL_ID = _s("Календарь, по умолчанию primary — основной")

TOOLS = [
    {"name": "calendar_events", "read": True,
     "description": "События Google Календаря за период (по умолчанию — ближайшие 7 дней). Время — в поясе календаря.",
     "props": {"from_date": _s("С какой даты, YYYY-MM-DD (по умолчанию сегодня)"),
               "to_date": _s("По какую дату включительно, YYYY-MM-DD"),
               "query": _s("Искать по тексту события"), "calendar_id": _CAL_ID},
     "required": []},
    {"name": "calendar_create_event", "read": False,
     "description": "Создать событие в Google Календаре. start/end — 'YYYY-MM-DD HH:MM' (или 'YYYY-MM-DD' — на весь "
                    "день), в поясе календаря. Без end — час (или один день).",
     "props": {"title": _s("Название"), "start": _s("Начало"), "end": _s("Конец"),
               "location": _s("Место"), "description": _s("Описание"),
               "remind_minutes": {"type": "integer", "description": "Напомнить за N минут (уведомление Google)"},
               "calendar_id": _CAL_ID},
     "required": ["title", "start"]},
    {"name": "calendar_update_event", "read": False,
     "description": "Изменить событие: перенести, переименовать, поменять место или описание. Меняются только "
                    "переданные поля.",
     "props": {"event_id": _s("id события из calendar_events"), "title": _s("Название"), "start": _s("Начало"),
               "end": _s("Конец"), "location": _s("Место"), "description": _s("Описание"), "calendar_id": _CAL_ID},
     "required": ["event_id"]},
    {"name": "calendar_delete_event", "read": False,
     "description": "Удалить (отменить) событие календаря.",
     "props": {"event_id": _s("id события"), "calendar_id": _CAL_ID},
     "required": ["event_id"]},
    {"name": "gmail_search", "read": True,
     "description": "Найти письма в Gmail. query — синтаксис поиска Gmail: from:, subject:, newer_than:7d, is:unread.",
     "props": {"query": _s("Запрос; пусто — последние письма во входящих"),
               "limit": {"type": "integer", "description": "Сколько, по умолчанию 10, максимум 30"}},
     "required": []},
    {"name": "gmail_read", "read": True,
     "description": "Прочитать письмо целиком по id из gmail_search.",
     "props": {"message_id": _s("id письма")}, "required": ["message_id"]},
    {"name": "gmail_create_draft", "read": False,
     "description": "Подготовить черновик письма в Gmail. НЕ отправляет — пользователь отправит сам из Gmail. "
                    "Для ответа укажи reply_to_message_id — черновик встанет в ту же переписку.",
     "props": {"to": _s("Кому (через запятую)"), "subject": _s("Тема"), "body": _s("Текст письма"),
               "reply_to_message_id": _s("id письма, на которое отвечаем")},
     "required": ["body"]},
]


def _cal(a):
    return quote(a.get("calendar_id") or "primary", safe="@.")


async def _cal_tz(api, cal: str) -> ZoneInfo:
    info = await api.req("GET", f"{CAL}/calendars/{cal}", params={"fields": "timeZone"})
    return ZoneInfo(info.get("timeZone") or "UTC")


def _when(value: str, tz: ZoneInfo) -> Dict[str, Any]:
    v = value.strip().replace("T", " ")
    if len(v) == 10:
        datetime.strptime(v, "%Y-%m-%d")
        return {"date": v}
    dt = datetime.strptime(v[:16], "%Y-%m-%d %H:%M").replace(tzinfo=tz)
    return {"dateTime": dt.isoformat(), "timeZone": tz.key}


def _event_line(e: Dict[str, Any]) -> str:
    st, en = e.get("start", {}), e.get("end", {})
    if st.get("dateTime"):
        when = st["dateTime"][:16].replace("T", " ") + "–" + en.get("dateTime", "")[11:16]
    else:
        when = f"{st.get('date')} (весь день)"
    loc = f" · {e['location']}" if e.get("location") else ""
    return f"- {when} · {e.get('summary', '(без названия)')}{loc} · id={e.get('id')}"


def _headers(msg: Dict[str, Any]) -> Dict[str, str]:
    return {h["name"].lower(): h["value"] for h in (msg.get("payload") or {}).get("headers", [])}


def _html_to_text(text: str) -> str:
    text = re.sub(r"(?is)<(style|script)\b.*?</\1>", "", text)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\n{3,}", "\n\n", html.unescape(text))


def body_text(part: Dict[str, Any]) -> str:
    mime = part.get("mimeType", "")
    data = (part.get("body") or {}).get("data")
    if data and mime in ("text/plain", "text/html"):
        text = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")
        return _html_to_text(text) if mime == "text/html" else text
    parts = part.get("parts") or []
    plain = [p for p in parts if p.get("mimeType") == "text/plain"]
    for p in plain + [p for p in parts if p not in plain]:
        t = body_text(p)
        if t.strip():
            return t
    return ""


async def call(api, name: str, a: Dict[str, Any], clip) -> str:
    if name == "calendar_events":
        cal = _cal(a)
        tz = await _cal_tz(api, cal)
        if a.get("from_date"):
            start = datetime.strptime(a["from_date"], "%Y-%m-%d").replace(tzinfo=tz)
        else:
            start = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
        if a.get("to_date"):
            end = datetime.strptime(a["to_date"], "%Y-%m-%d").replace(tzinfo=tz) + timedelta(days=1)
        else:
            end = start + timedelta(days=7)
        params = {"timeMin": start.isoformat(), "timeMax": end.isoformat(), "singleEvents": "true",
                  "orderBy": "startTime", "maxResults": "100", "timeZone": tz.key}
        if a.get("query"):
            params["q"] = a["query"]
        items = (await api.req("GET", f"{CAL}/calendars/{cal}/events", params=params)).get("items", [])
        now = datetime.now(tz).strftime("%Y-%m-%d %H:%M, %A")
        return (f"Пояс календаря: {tz.key}, сейчас {now}\n"
                + ("\n".join(_event_line(e) for e in items) or "Событий нет."))

    if name in ("calendar_create_event", "calendar_update_event"):
        cal = _cal(a)
        tz = await _cal_tz(api, cal)
        body: Dict[str, Any] = {}
        for k, field in (("title", "summary"), ("location", "location"), ("description", "description")):
            if a.get(k):
                body[field] = a[k]
        if a.get("start"):
            body["start"] = _when(a["start"], tz)
            if a.get("end"):
                body["end"] = _when(a["end"], tz)
            elif "date" in body["start"]:
                d = datetime.strptime(body["start"]["date"], "%Y-%m-%d") + timedelta(days=1)
                body["end"] = {"date": d.strftime("%Y-%m-%d")}
            else:
                d = datetime.fromisoformat(body["start"]["dateTime"]) + timedelta(hours=1)
                body["end"] = {"dateTime": d.isoformat(), "timeZone": tz.key}
        elif a.get("end"):
            body["end"] = _when(a["end"], tz)
        if a.get("remind_minutes") is not None:
            body["reminders"] = {"useDefault": False,
                                 "overrides": [{"method": "popup", "minutes": int(a["remind_minutes"])}]}
        base = f"{CAL}/calendars/{cal}/events"
        if name == "calendar_create_event":
            e = await api.req("POST", base, json_body=body)
            return "Создано: " + _event_line(e) + f" {e.get('htmlLink', '')}"
        e = await api.req("PATCH", f"{base}/{quote(a['event_id'], safe='')}", json_body=body)
        return "Изменено: " + _event_line(e)

    if name == "calendar_delete_event":
        await api.req("DELETE", f"{CAL}/calendars/{_cal(a)}/events/{quote(a['event_id'], safe='')}")
        return "Событие удалено."

    if name == "gmail_search":
        params = {"maxResults": str(max(1, min(int(a.get("limit") or 10), 30))), "q": a.get("query") or "in:inbox"}
        ids = [m["id"] for m in (await api.req("GET", f"{GMAIL}/messages", params=params)).get("messages", [])]
        lines = []
        for mid in ids:
            m = await api.req("GET", f"{GMAIL}/messages/{mid}", params=[
                ("format", "metadata"), ("metadataHeaders", "From"), ("metadataHeaders", "Subject"),
                ("metadataHeaders", "Date")])
            h = _headers(m)
            unread = " · непрочитано" if "UNREAD" in m.get("labelIds", []) else ""
            lines.append(f"- {h.get('date', '')[:25]} · {h.get('from', '')} · «{h.get('subject', '')}»{unread} "
                         f"id={mid}\n  {m.get('snippet', '')[:160]}")
        return "\n".join(lines) or "Писем не нашлось."

    if name == "gmail_read":
        m = await api.req("GET", f"{GMAIL}/messages/{quote(a['message_id'], safe='')}", params={"format": "full"})
        h = _headers(m)
        head = (f"От: {h.get('from', '')}\nКому: {h.get('to', '')}\nДата: {h.get('date', '')}\n"
                f"Тема: {h.get('subject', '')}\n\n")
        return clip(head + (body_text(m.get("payload") or {}).strip() or m.get("snippet", "")))

    if name == "gmail_create_draft":
        msg = EmailMessage()
        draft: Dict[str, Any] = {}
        to, subject = a.get("to"), a.get("subject")
        if a.get("reply_to_message_id"):
            orig = await api.req("GET", f"{GMAIL}/messages/{quote(a['reply_to_message_id'], safe='')}", params=[
                ("format", "metadata"), ("metadataHeaders", "Message-ID"), ("metadataHeaders", "Subject"),
                ("metadataHeaders", "From"), ("metadataHeaders", "References")])
            h = _headers(orig)
            if h.get("message-id"):
                msg["In-Reply-To"] = h["message-id"]
                msg["References"] = (h.get("references", "") + " " + h["message-id"]).strip()
            orig_subj = h.get("subject", "")
            subject = subject or (orig_subj if orig_subj.lower().startswith("re:") else f"Re: {orig_subj}")
            to = to or h.get("from", "")
            draft["threadId"] = orig.get("threadId")
        if to:
            msg["To"] = to
        msg["Subject"] = subject or ""
        msg.set_content(a["body"])
        draft["raw"] = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        d = await api.req("POST", f"{GMAIL}/drafts", json_body={"message": draft})
        return (f"Черновик готов (id={d.get('id')}): кому {to or '—'}, тема «{subject or ''}». "
                "Отправить — в Gmail, папка «Черновики».")
    raise ValueError(f"Нет такого инструмента: {name}")

"""Распознавание голосовых через Groq (Whisper Large V3 Turbo, ~$0.04 за час аудио).

Используют бот (голосовые, кружки, аудио) и веб (кнопка микрофона). Аудио уходит
в Groq — стороннему сервису; ключ — GROQ_API_KEY в .env, без него голосовые
вежливо отклоняются. Минуты пишем в data/stt.jsonl для статистики.
"""

import json
import time
from pathlib import Path
from typing import Optional

import aiohttp

from config.settings import settings
from src.utils.logger import setup_logger

logger = setup_logger(__name__)

URL = "https://api.groq.com/openai/v1/audio/transcriptions"
MODEL = "whisper-large-v3-turbo"
MAX_BYTES = 25 * 1024 * 1024  # потолок Groq на файл
# Whisper на коротких фразах путает близкие языки — подсказываем язык из настроек Telegram
LANGS = {"ru", "en", "es", "uk", "de", "fr", "it", "pt", "kk", "be"}


class TranscribeError(Exception):
    pass


def available() -> bool:
    return bool(settings.groq_api_key)


async def transcribe(data: bytes, filename: str, lang: Optional[str] = None,
                     user_id: Optional[int] = None) -> str:
    if not available():
        raise TranscribeError("Распознавание голоса не настроено.")
    if len(data) > MAX_BYTES:
        raise TranscribeError("Запись слишком длинная — больше 25 МБ.")
    form = aiohttp.FormData()
    form.add_field("file", data, filename=filename)
    form.add_field("model", MODEL)
    form.add_field("response_format", "verbose_json")
    form.add_field("temperature", "0")
    if lang and lang.split("-")[0] in LANGS:
        form.add_field("language", lang.split("-")[0])
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as http:
            async with http.post(URL, data=form, headers={"Authorization": f"Bearer {settings.groq_api_key}"}) as r:
                body = await r.json(content_type=None)
                if r.status >= 300:
                    msg = (body.get("error") or {}).get("message", "") if isinstance(body, dict) else ""
                    raise TranscribeError(f"Groq {r.status}: {msg[:200]}")
    except aiohttp.ClientError as e:
        raise TranscribeError(f"Groq недоступен: {e}")
    text = (body.get("text") or "").strip()
    try:
        with open(Path(settings.data_dir) / "stt.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.time(), "user_id": user_id,
                                "seconds": round(float(body.get("duration") or 0), 1)}) + "\n")
    except Exception:
        pass
    return text

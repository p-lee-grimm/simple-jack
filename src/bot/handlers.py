"""Telegram bot message handlers."""

import asyncio
import json
import time
import uuid
from types import SimpleNamespace
from dataclasses import dataclass, field
from html import escape as html_escape
from typing import List, Dict, Any, Optional
from telegram import Update, Message, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes
from telegram.error import BadRequest, NetworkError
from src.claude.executor import execute_claude, MODEL_ALIASES, EFFORT_LEVELS
from src.bot.users import get_profile, is_allowed, is_owner, read_file_as
from src.claude.session_manager import session_manager
from src.claude import busy
from src.web import auth as web_auth
from src.claude.permission_handler import permission_manager
from src.claude.question_handler import question_manager
from src.claude.auth_flow import login_flow, is_auth_error
from src.media.downloader import (download_photo, download_document, copy_to_workspace,
                                  FileTooBig, human_size)
from src.utils.message_splitter import split_message
from src.utils.markdown_to_html import safe_markdown_to_html
from config.settings import settings
from src.utils.logger import setup_logger


logger = setup_logger(__name__)


# Telegram message size limit
TELEGRAM_MAX_MESSAGE_LENGTH = 4096

# Sessions shown per page in /switch
SESSIONS_PER_PAGE = 8

# Active stop events by (chat_id, message_id) — message ids are only unique per chat
active_stop_events: Dict[tuple, asyncio.Event] = {}

# Pending file downloads with creation timestamp for TTL-based cleanup.
# NOTE: in-process only — entries are lost on restart. For multi-process/multi-user
# deployments this would need to move to a shared store (e.g. Redis).
_DOWNLOAD_TTL_SECONDS = 86400  # 24 hours


@dataclass
class _DownloadEntry:
    files: list
    user_id: int
    created_at: float = field(default_factory=time.monotonic)


# File sets offered as per-file buttons (created files + activity log).
# Buttons stay clickable until the entry expires.
_file_sets: Dict[str, _DownloadEntry] = {}

# File buttons shown per keyboard page
FILE_BUTTONS_PER_PAGE = 8


def _prune_downloads() -> None:
    """Remove file sets older than _DOWNLOAD_TTL_SECONDS."""
    cutoff = time.monotonic() - _DOWNLOAD_TTL_SECONDS
    stale = [k for k, v in _file_sets.items() if v.created_at < cutoff]
    for k in stale:
        del _file_sets[k]


# Per-user locks to serialize message processing.
# NOTE: _user_locks grows by one entry per unique user and is never pruned.
# For multi-user deployments consider WeakValueDictionary or LRU eviction.
_user_locks: Dict[int, asyncio.Lock] = {}


# Идущие ответы гостей: id -> (stop_event, message) — их прерывает usage при исчерпании лимита
_guest_runs: Dict[int, tuple] = {}


async def _interrupt_guest_runs(text: str) -> None:
    for stop_event, message in list(_guest_runs.values()):
        if not stop_event.is_set():
            try:
                await message.reply_text(text)
            except Exception:
                pass
            stop_event.set()


def _register_interrupt_hook() -> None:
    from src.ops import usage
    if _interrupt_guest_runs not in usage.interrupt_hooks:
        usage.interrupt_hooks.append(_interrupt_guest_runs)


_register_interrupt_hook()


# Тексты, присланные, пока Claude отвечал на прошлое: уйдут одним следующим ходом
_queued_texts: Dict[int, List[str]] = {}


def _get_user_lock(user_id: int) -> asyncio.Lock:
    """Get or create an asyncio lock for a specific user.

    Uses dict.setdefault which is atomic in CPython, avoiding a race condition
    under concurrent_updates=True where two coroutines could both pass an
    'if user_id not in _user_locks' check simultaneously.
    """
    return _user_locks.setdefault(user_id, asyncio.Lock())


async def _reply_with_retry(message: Message, text: str, **kwargs) -> None:
    """Send a reply with automatic retry on network errors."""
    for attempt in range(3):
        try:
            await message.reply_text(text, **kwargs)
            return
        except BadRequest:  # подкласс NetworkError, но повтор того же текста не поможет
            raise
        except NetworkError as e:
            if attempt < 2:
                logger.warning(f"Network error sending reply (attempt {attempt + 1}/3): {e}, retrying...")
                await asyncio.sleep(2 ** attempt)
            else:
                logger.error(f"Failed to send reply after 3 attempts: {e}")
                raise


def create_streaming_callback(status_message: Message, stop_event: asyncio.Event,
                              timer_only: bool = False):
    """Create a callback function for streaming Claude output updates.

    timer_only — настройка «Пока отвечает: только таймер»: вместо текста ответа
    раз в минуту обновляется время.
    """
    last_text = ""
    started = time.monotonic()

    async def update_callback(text: str):
        nonlocal last_text

        if timer_only:
            minutes = int(time.monotonic() - started) // 60
            text = f"⌛ {minutes} мин" if minutes else ""
        if text == last_text:
            return

        last_text = text

        display_text = text
        if len(text) > TELEGRAM_MAX_MESSAGE_LENGTH - 100:
            display_text = text[:TELEGRAM_MAX_MESSAGE_LENGTH - 100] + "\n\n... (продолжение следует)"

        try:
            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("🛑 Прекратить", callback_data=f"stop_{status_message.message_id}")]
            ])

            await status_message.edit_text(
                f"⏳ Обрабатываю запрос...\n\n{display_text}",
                reply_markup=keyboard,
                disable_web_page_preview=True
            )
        except BadRequest as e:
            if "message is not modified" not in str(e).lower():
                logger.warning(f"Failed to update streaming message: {e}")
        except Exception as e:
            logger.warning(f"Unexpected error updating streaming message: {e}")

    return update_callback


async def stop_button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle stop button press."""
    query = update.callback_query
    if not is_allowed(query.from_user.username, query.from_user.id):
        await query.answer("⛔ Доступ запрещён.")
        return
    await query.answer()

    callback_data = query.data
    if not callback_data.startswith("stop_"):
        return

    raw_id = callback_data.split("_", 1)[1]
    if not raw_id.isdigit():
        # Clicked before real message ID was set (stop_temp)
        return

    message_id = int(raw_id)
    key = (query.message.chat_id, message_id)

    if key in active_stop_events:
        stop_event = active_stop_events[key]
        stop_event.set()
        logger.info(f"Stop event set for message {message_id}")

        try:
            await query.edit_message_text(
                "🛑 Остановка выполнения...",
                reply_markup=None
            )
        except BadRequest:
            pass


async def permission_button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle permission approve/deny button press."""
    query = update.callback_query
    if not is_allowed(query.from_user.username, query.from_user.id):
        await query.answer("⛔ Доступ запрещён.")
        return
    await query.answer()

    data = query.data
    if data.startswith("perm_once_"):
        request_id = data[len("perm_once_"):]
        level = "once"
    elif data.startswith("perm_session_"):
        request_id = data[len("perm_session_"):]
        level = "session"
    elif data.startswith("perm_always_"):
        request_id = data[len("perm_always_"):]
        level = "always"
    elif data.startswith("perm_deny_"):
        request_id = data[len("perm_deny_"):]
        level = "deny"
    else:
        return

    resolved = permission_manager.resolve(request_id, level)

    if resolved:
        level_labels = {
            "once": "✅ Одобрено (один раз)",
            "session": "📌 Одобрено для сессии",
            "always": "🔒 Одобрено навсегда",
            "deny": "❌ Отклонено",
        }
        status_text = level_labels.get(level, "✅ Одобрено")
        try:
            original_text = query.message.text or ""
            await query.edit_message_text(
                f"{original_text}\n\n{status_text}",
                reply_markup=None
            )
        except BadRequest:
            pass
    else:
        try:
            await query.edit_message_text(
                "⚠️ Запрос разрешения уже истёк или был обработан.",
                reply_markup=None
            )
        except BadRequest:
            pass


async def question_button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle question answer button press (single-select, multi-select toggle, done, other)."""
    query = update.callback_query
    if not is_allowed(query.from_user.username, query.from_user.id):
        await query.answer("⛔ Доступ запрещён.")
        return
    data = query.data  # format: q_{request_id}_{question_idx}_{action}

    parts = data.split("_")
    if len(parts) < 4:
        await query.answer()
        return

    request_id = parts[1]
    question_idx = int(parts[2])
    action = "_".join(parts[3:])  # handles "other", "done", or option index

    request = question_manager.get_request(request_id)
    if request is None:
        await query.answer("Вопрос уже обработан или истёк.")
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except BadRequest:
            pass
        return

    question = request.questions[question_idx] if question_idx < len(request.questions) else None
    if question is None:
        await query.answer()
        return

    is_multi = question.get("multiSelect", False)
    options = question.get("options", [])

    if action == "other":
        # User wants to type a custom answer
        await query.answer("Отправьте текстовый ответ следующим сообщением.")
        chat_id = query.message.chat_id
        question_manager.set_awaiting_text(chat_id, request_id, question_idx)
        try:
            await query.edit_message_text(
                query.message.text + "\n\n⌨️ Ожидаю текстовый ответ...",
                reply_markup=None,
            )
        except BadRequest:
            pass
        return

    if action == "done":
        # Finalize multi-select
        await query.answer()
        all_done = question_manager.finalize_multi_select(request_id, question_idx)
        answer = request.answers.get(question_idx, "(ничего не выбрано)")
        try:
            await query.edit_message_text(
                query.message.text + f"\n\n✅ Ответ: {answer}",
                reply_markup=None,
            )
        except BadRequest:
            pass
        return

    # Numeric option index
    try:
        option_idx = int(action)
    except ValueError:
        await query.answer()
        return

    if option_idx >= len(options):
        await query.answer()
        return

    if is_multi:
        # Toggle selection
        selections = question_manager.toggle_multi_select(request_id, question_idx, option_idx)
        await query.answer()

        # Rebuild keyboard with checkmarks
        keyboard_buttons = []
        for i, opt in enumerate(options):
            label = opt.get("label", f"Option {i+1}")
            prefix = "✅ " if i in selections else ""
            keyboard_buttons.append(
                [InlineKeyboardButton(f"{prefix}{label}", callback_data=f"q_{request_id}_{question_idx}_{i}")]
            )
        keyboard_buttons.append(
            [InlineKeyboardButton("✏️ Другой ответ", callback_data=f"q_{request_id}_{question_idx}_other"),
             InlineKeyboardButton("✔️ Готово", callback_data=f"q_{request_id}_{question_idx}_done")]
        )
        try:
            await query.edit_message_reply_markup(
                reply_markup=InlineKeyboardMarkup(keyboard_buttons)
            )
        except BadRequest:
            pass
    else:
        # Single select — set answer immediately
        await query.answer()
        label = options[option_idx].get("label", f"Option {option_idx+1}")
        question_manager.set_answer(request_id, question_idx, label)
        try:
            await query.edit_message_text(
                query.message.text + f"\n\n✅ Ответ: {label}",
                reply_markup=None,
            )
        except BadRequest:
            pass


async def question_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle free-text answer for 'Other' question option. Returns True if handled."""
    chat_id = update.message.chat_id
    pending = question_manager.get_awaiting_text(chat_id)
    if pending is None:
        return False

    request_id, question_idx = pending
    question_manager.clear_awaiting_text(chat_id)

    answer_text = update.message.text
    question_manager.set_answer(request_id, question_idx, answer_text)

    await update.message.reply_text(f"✅ Ответ принят: {answer_text}")
    return True


def create_question_callback(chat, reply_to_message_id: int, tracked_ids: set):
    """
    Create a question callback for the executor.

    Sends each question as a Telegram message with inline keyboard buttons.
    Returns answers dict or None on timeout/cancel.
    """
    async def on_question(tool_input: Dict[str, Any]) -> Dict[int, str]:
        questions = tool_input.get("questions", [])
        if not questions:
            return {}

        request_id = str(uuid.uuid4())[:8]
        tracked_ids.add(request_id)
        request = question_manager.create_request(request_id, questions)

        # Send each question as a separate message with buttons
        for idx, question in enumerate(questions):
            q_text = question.get("question", "Вопрос без текста")
            header = question.get("header", "")
            options = question.get("options", [])
            is_multi = question.get("multiSelect", False)

            # Build message text
            msg_lines = []
            if header:
                msg_lines.append(f"❓ [{header}]")
            msg_lines.append(q_text)
            if is_multi:
                msg_lines.append("\n(можно выбрать несколько)")

            # Add option descriptions
            for i, opt in enumerate(options):
                desc = opt.get("description", "")
                if desc:
                    msg_lines.append(f"  {opt.get('label', '')}: {desc}")

            msg_text = "\n".join(msg_lines)

            # Build keyboard
            keyboard_buttons = []
            for i, opt in enumerate(options):
                label = opt.get("label", f"Option {i+1}")
                keyboard_buttons.append(
                    [InlineKeyboardButton(label, callback_data=f"q_{request_id}_{idx}_{i}")]
                )

            if is_multi:
                keyboard_buttons.append(
                    [InlineKeyboardButton("✏️ Другой ответ", callback_data=f"q_{request_id}_{idx}_other"),
                     InlineKeyboardButton("✔️ Готово", callback_data=f"q_{request_id}_{idx}_done")]
                )
            else:
                keyboard_buttons.append(
                    [InlineKeyboardButton("✏️ Другой ответ", callback_data=f"q_{request_id}_{idx}_other")]
                )

            await chat.send_message(
                msg_text,
                reply_markup=InlineKeyboardMarkup(keyboard_buttons),
                reply_to_message_id=reply_to_message_id,
            )

        # Wait for all answers
        try:
            answers = await asyncio.wait_for(request.response_future, timeout=300)
            return answers
        except asyncio.TimeoutError:
            question_manager.cancel(request_id)
            logger.info("Question request timed out")
            return None

    return on_question


def format_tool_description(tool_name: str, tool_input: dict) -> str:
    """Format tool info for permission request display."""
    if tool_name == "Bash":
        cmd = tool_input.get("command", "")
        desc = tool_input.get("description", "")
        if len(cmd) > 500:
            cmd = cmd[:500] + "..."
        text = f"Команда: {cmd}"
        if desc:
            text += f"\nОписание: {desc}"
        return text
    elif tool_name in ("Write", "Edit"):
        path = tool_input.get("file_path", "")
        return f"Файл: {path}"
    elif tool_name == "Read":
        path = tool_input.get("file_path", "")
        return f"Файл: {path}"
    else:
        try:
            input_str = json.dumps(tool_input, indent=2, ensure_ascii=False)
            if len(input_str) > 500:
                input_str = input_str[:500] + "..."
            return f"Параметры:\n{input_str}"
        except Exception:
            return str(tool_input)[:500]


def create_permission_callback(chat, reply_to_message_id: int, tracked_ids: set, session, user_id: int):
    """
    Create a permission request callback for the executor.

    Sends a single consolidated permission message with all unique tools.
    User approves/denies all at once, choosing the approval duration.
    """
    async def on_permission_request(denials: List[Dict[str, Any]]) -> List[str]:
        # Deduplicate by tool_name, keep first example of each
        seen = {}
        for denial in denials:
            tool_name = denial.get("tool_name", "Unknown")
            if tool_name not in seen:
                seen[tool_name] = denial

        # Build consolidated description
        lines = []
        for tool_name, denial in seen.items():
            tool_input = denial.get("tool_input", {})
            desc = format_tool_description(tool_name, tool_input)
            lines.append(f"• {tool_name}: {desc}")

        request_id = str(uuid.uuid4())[:8]
        tracked_ids.add(request_id)
        unique_tools = list(seen.keys())

        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Один раз", callback_data=f"perm_once_{request_id}"),
                InlineKeyboardButton("📌 Для сессии", callback_data=f"perm_session_{request_id}"),
            ],
            [
                InlineKeyboardButton("🔒 Всегда", callback_data=f"perm_always_{request_id}"),
                InlineKeyboardButton("❌ Отклонить", callback_data=f"perm_deny_{request_id}"),
            ],
        ])

        # Split description into messages if too long
        header = "🔐 Запрос разрешений\n\n"
        max_len = TELEGRAM_MAX_MESSAGE_LENGTH - 100  # reserve space

        # Build chunks, accounting for header in first chunk
        chunks = []
        current_chunk = ""
        first_chunk_max = max_len - len(header)
        for line in lines:
            # Truncate individual lines that are too long
            if len(line) > max_len:
                line = line[:max_len - 3] + "..."
            limit = first_chunk_max if not chunks and not current_chunk else max_len
            if current_chunk and len(current_chunk) + len(line) + 1 > limit:
                chunks.append(current_chunk)
                current_chunk = line
            else:
                current_chunk = (current_chunk + "\n" + line) if current_chunk else line
        if current_chunk:
            chunks.append(current_chunk)

        try:
            if len(chunks) <= 1:
                perm_text = f"{header}{chunks[0] if chunks else ''}"
                await chat.send_message(
                    perm_text,
                    reply_markup=keyboard,
                    reply_to_message_id=reply_to_message_id,
                )
            else:
                for i, chunk in enumerate(chunks):
                    if i == 0:
                        await chat.send_message(
                            f"{header}{chunk}",
                            reply_to_message_id=reply_to_message_id,
                        )
                    elif i == len(chunks) - 1:
                        await chat.send_message(
                            chunk,
                            reply_markup=keyboard,
                            reply_to_message_id=reply_to_message_id,
                        )
                    else:
                        await chat.send_message(
                            chunk,
                            reply_to_message_id=reply_to_message_id,
                        )
        except BadRequest as e:
            logger.error(f"Failed to send permission request message: {e}")
            # Fallback: send truncated version
            fallback = f"{header}Инструменты: {', '.join(unique_tools)}"
            await chat.send_message(
                fallback,
                reply_markup=keyboard,
                reply_to_message_id=reply_to_message_id,
            )

        request = permission_manager.create_request(
            ",".join(unique_tools), {}, request_id
        )

        try:
            level = await asyncio.wait_for(request.response_future, timeout=300)
        except asyncio.TimeoutError:
            permission_manager.resolve(request_id, "deny")
            logger.info(f"Permission request timed out for {unique_tools}")
            return []

        if level == "deny":
            return []

        # Persist approval based on level
        if level == "session":
            session.approved_tools.update(unique_tools)
            session_manager.save_session(session)
            logger.info(f"Approved for session: {unique_tools}")
        elif level == "always":
            always = session_manager.load_always_approved(user_id)
            always.update(unique_tools)
            session_manager.save_always_approved(user_id, always)
            session.approved_tools.update(unique_tools)
            session_manager.save_session(session)
            logger.info(f"Approved always: {unique_tools}")

        return unique_tools

    return on_permission_request


def create_mcp_confirm(chat, reply_to_message_id: int, tracked_ids: set):
    """Подтверждение записи во внешний сервис (Notion и т.п.) — спрашивает MCP-шлюз.

    Кнопки те же perm_*, их разбирает permission_button_callback; «Всегда» тут
    нет нарочно: запись в чужие документы каждый раз видна человеку.
    """
    async def confirm(item: Dict[str, Any]) -> Optional[str]:
        request_id = str(uuid.uuid4())[:8]
        tracked_ids.add(request_id)
        text = f"🔐 Claude хочет изменить данные\n\n• {item['tool']}"
        if item.get("summary"):
            text += f" · {item['summary']}"
        detail = item.get("detail") or ""
        if detail:
            text += f"\n\n{detail[:3000]}"
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Разрешить", callback_data=f"perm_once_{request_id}"),
            InlineKeyboardButton("📌 В этом диалоге", callback_data=f"perm_session_{request_id}"),
        ], [InlineKeyboardButton("❌ Отклонить", callback_data=f"perm_deny_{request_id}")]])
        request = permission_manager.create_request(item["tool"], {}, request_id)
        await chat.send_message(text[:TELEGRAM_MAX_MESSAGE_LENGTH], reply_markup=keyboard,
                                reply_to_message_id=reply_to_message_id)
        try:
            return await asyncio.wait_for(request.response_future, timeout=900)
        except asyncio.TimeoutError:
            permission_manager.resolve(request_id, "deny")
            return None

    return confirm


async def send_response_html(update: Update, response_text: str):
    """Send final response as a new message (preserves chat history).

    The streaming status message must be deleted by the caller before calling
    this function; it is not managed here.
    """
    html_text, parse_mode = safe_markdown_to_html(response_text)

    logger.debug(f"send_response_html: input_len={len(response_text)}, html_len={len(html_text)}, has_backtick={'`' in response_text}, has_code_tag={'<code>' in html_text}")

    # Send final response as new message(s) — they persist in chat history
    chunks = split_message(html_text, is_html=True)
    for chunk in chunks:
        if not chunk.strip():
            continue
        try:
            await _reply_with_retry(
                update.message,
                chunk,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except BadRequest as e:
            logger.warning(f"HTML send failed (BadRequest): {e}")
            # Fallback: send as plain text
            plain_chunks = split_message(response_text)
            for pc in plain_chunks:
                if pc.strip():
                    await _reply_with_retry(update.message, pc)
            return


def _human_size(size_bytes: int) -> str:
    """Return human-readable file size."""
    for unit in ("B", "KB", "MB"):
        if size_bytes < 1024:
            return f"{size_bytes:.0f} {unit}" if unit == "B" else f"{size_bytes:.1f} {unit}"
        size_bytes /= 1024
    return f"{size_bytes:.1f} GB"


async def send_created_files(update: Update, created_files):
    """Show a summary of created files with one download button per file."""
    if tg_pref(update.effective_user.id, "tg_files") == "off":
        return
    created_files = _sendable(update, created_files)
    if not created_files:
        return

    valid_files = []
    warnings = []
    for file_path in created_files:
        try:
            size = file_path.stat().st_size
            if size > settings.max_upload_bytes:
                warnings.append(
                    f"⚠️ {html_escape(file_path.name)} — слишком большой (> {settings.max_upload_mb} MB)"
                )
            else:
                valid_files.append((file_path, size))
        except Exception as e:
            logger.error(f"Failed to stat file {file_path}: {e}")
            warnings.append(f"⚠️ {html_escape(file_path.name)} — ошибка доступа")

    lines = ["📎 <b>Файлы (новые и изменённые):</b>\n"]
    for fp, size in valid_files[:30]:
        lines.append(f"  • <code>{html_escape(fp.name)}</code>  ({_human_size(size)})")
    if len(valid_files) > 30:
        lines.append(f"  ... и ещё {len(valid_files) - 30} — см. кнопки ниже")
    for w in warnings:
        lines.append(w)

    if not valid_files:
        # Only warnings, no downloadable files
        await update.message.reply_text("\n".join(lines), parse_mode="HTML")
        return

    set_id = _register_file_set([fp for fp, _ in valid_files], update.effective_user.id)

    await update.message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=_build_file_keyboard(set_id, page=0),
    )


# Свёрнутые списки действий: id -> (полный текст, клавиатура файлов, user_id, created_at)
_collapsed_logs: Dict[str, tuple] = {}


def _prune_collapsed() -> None:
    cutoff = time.monotonic() - _DOWNLOAD_TTL_SECONDS
    for k in [k for k, v in _collapsed_logs.items() if v[3] < cutoff]:
        del _collapsed_logs[k]


def _plural_actions(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} действие"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} действия"
    return f"{n} действий"


async def send_tool_activity_log(update: Update, tool_actions, skip=()):
    """Send a compact summary of tools Claude used during execution."""
    if not tool_actions:
        return
    mode = tg_pref(update.effective_user.id, "tg_actions")
    if mode == "off":
        return

    # Group by tool name, deduplicate
    tool_icons = {
        "Bash": "⚙️",
        "Read": "📄",
        "Write": "✏️",
        "Edit": "✏️",
        "Glob": "🔍",
        "Grep": "🔍",
        "Task": "📦",
    }

    lines = []
    for action in tool_actions:
        icon = tool_icons.get(action.tool_name, "🔧")
        summary = action.summary
        if len(summary) > 60:
            summary = summary[:57] + "..."
        lines.append(f"  {icon} <code>{html_escape(action.tool_name)}</code>: {html_escape(summary)}")

    if len(lines) > 15:
        lines = lines[:15]
        lines.append(f"  ... и ещё {len(tool_actions) - 15} действий")

    msg = "📝 <b>Действия:</b>\n" + "\n".join(lines)

    if len(msg) > TELEGRAM_MAX_MESSAGE_LENGTH:
        msg = msg[:TELEGRAM_MAX_MESSAGE_LENGTH - 3] + "..."

    # Remove surrogate characters that break UTF-8 encoding
    msg = msg.encode('utf-8', errors='replace').decode('utf-8')

    set_id = _register_file_set(
        [f for f in _sendable(update, _files_from_actions(tool_actions)) if f not in set(skip)],
        update.effective_user.id
    )
    keyboard = _build_file_keyboard(set_id, page=0) if set_id else None

    if mode == "short":
        _prune_collapsed()
        log_id = str(uuid.uuid4())[:8]
        _collapsed_logs[log_id] = (msg, keyboard, update.effective_user.id, time.monotonic())
        msg = f"📝 {_plural_actions(len(tool_actions))}"
        show = [InlineKeyboardButton("Показать", callback_data=f"act_{log_id}")]
        keyboard = InlineKeyboardMarkup([show] + list(keyboard.inline_keyboard if keyboard else []))

    try:
        await _reply_with_retry(
            update.message, msg, parse_mode="HTML", reply_markup=keyboard
        )
    except (BadRequest, Exception) as e:
        logger.warning(f"Failed to send tool activity log: {e}")


async def actions_expand_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """«Показать» под свёрнутым списком действий: act_<id>."""
    query = update.callback_query
    entry = _collapsed_logs.get(query.data[len("act_"):])
    if entry is None or entry[2] != query.from_user.id:
        await query.answer("⚠️ Список устарел.", show_alert=True)
        return
    await query.answer()
    text, keyboard, _, _ = entry
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
    except BadRequest as e:
        logger.warning(f"Failed to expand actions log: {e}")


def _files_from_actions(tool_actions) -> List:
    """Unique, sendable files Claude touched — written/edited first, then read."""
    written, read = [], []
    seen = set()
    for action in tool_actions:
        path = getattr(action, "file_path", None)
        if path is None or path in seen:
            continue
        try:
            if not path.is_file() or path.stat().st_size > settings.max_upload_bytes:
                continue
        except OSError:
            continue
        seen.add(path)
        (written if action.tool_name in ("Write", "Edit") else read).append(path)
    return written + read


def _sendable(update: Update, files) -> List:
    """A guest only gets files that really are inside their folder (symlinks resolved)."""
    profile = get_profile(update.effective_user.username, update.effective_user.id)
    if profile is None:
        return []
    if profile.is_owner:
        return list(files)
    return [f for f in files if profile.contains(f)]


def _register_file_set(files, user_id: int) -> Optional[str]:
    """Store a file set for button callbacks; returns its id (None if empty)."""
    if not files:
        return None
    _prune_downloads()
    set_id = str(uuid.uuid4())[:8]
    _file_sets[set_id] = _DownloadEntry(files=list(files), user_id=user_id)
    return set_id


def _build_file_keyboard(set_id: str, page: int) -> Optional[InlineKeyboardMarkup]:
    """One button per file on the given page, plus pagination when needed."""
    entry = _file_sets.get(set_id)
    if entry is None or not entry.files:
        return None

    files = entry.files
    total_pages = (len(files) + FILE_BUTTONS_PER_PAGE - 1) // FILE_BUTTONS_PER_PAGE
    page = max(0, min(page, total_pages - 1))
    start = page * FILE_BUTTONS_PER_PAGE

    rows = []
    for idx in range(start, min(start + FILE_BUTTONS_PER_PAGE, len(files))):
        name = files[idx].name
        if len(name) > 40:
            name = name[:37] + "..."
        rows.append([InlineKeyboardButton(
            f"📄 {name}", callback_data=f"f_{set_id}_{idx}"
        )])

    if total_pages > 1:
        prev_page = (page - 1) % total_pages
        next_page = (page + 1) % total_pages
        rows.append([
            InlineKeyboardButton("⬅️", callback_data=f"fp_{set_id}_{prev_page}"),
            InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data=f"fp_{set_id}_{page}"),
            InlineKeyboardButton("➡️", callback_data=f"fp_{set_id}_{next_page}"),
        ])

    return InlineKeyboardMarkup(rows)


def _parse_file_callback(data: str, prefix: str):
    """Parse '<prefix>_<set_id>_<int>' → (set_id, int) or (None, None)."""
    rest = data[len(prefix) + 1:]
    set_id, _, num = rest.rpartition("_")
    if not set_id or not num.isdigit():
        return None, None
    return set_id, int(num)


async def file_button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle a file button press — send that single file into the chat."""
    query = update.callback_query
    if not is_allowed(query.from_user.username, query.from_user.id):
        await query.answer("⛔ Доступ запрещён.")
        return

    set_id, index = _parse_file_callback(query.data, "f")
    entry = _file_sets.get(set_id) if set_id else None
    if (entry is None or index is None or index >= len(entry.files)
            or entry.user_id != query.from_user.id):
        await query.answer("⚠️ Ссылка устарела.", show_alert=True)
        return

    await query.answer()
    file_path = entry.files[index]
    profile = get_profile(query.from_user.username, query.from_user.id)

    try:
        if not file_path.is_file():
            await query.message.reply_text(f"⚠️ Файл больше не существует: {file_path.name}")
            return
        if file_path.stat().st_size > settings.max_upload_bytes:
            await query.message.reply_text(
                f"⚠️ {file_path.name} — слишком большой (> {settings.max_upload_mb} MB)"
            )
            return
        # Read with the user's own rights: a guest can't get a file they couldn't open
        data = await asyncio.to_thread(read_file_as, profile, file_path)
        await query.message.reply_document(
            document=data,
            filename=file_path.name,
            caption=f"📎 {file_path.name}",
        )
        logger.info(f"Sent file via button: {file_path}")
    except Exception as e:
        logger.error(f"Failed to send file {file_path}: {e}", exc_info=True)
        await query.message.reply_text(f"⚠️ Не удалось отправить файл {file_path.name}")


async def file_page_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle pagination arrows under a file list."""
    query = update.callback_query
    if not is_allowed(query.from_user.username, query.from_user.id):
        await query.answer("⛔ Доступ запрещён.")
        return

    set_id, page = _parse_file_callback(query.data, "fp")
    entry = _file_sets.get(set_id) if set_id else None
    keyboard = (_build_file_keyboard(set_id, page)
                if entry and entry.user_id == query.from_user.id and page is not None else None)
    if keyboard is None:
        await query.answer("⚠️ Ссылка устарела.", show_alert=True)
        return

    await query.answer()
    try:
        await query.edit_message_reply_markup(reply_markup=keyboard)
    except BadRequest:
        pass  # same page pressed — markup unchanged


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /start command."""
    welcome_message = (
        "👋 Привет! Я бот для работы с Claude Code.\n\n"
        "Отправьте мне любое сообщение, и я передам его Claude для обработки.\n\n"
        "Я поддерживаю:\n"
        "• Текстовые сообщения\n"
        "• Изображения\n"
        "• Документы\n"
        "• Голосовые и кружки — расшифрую и отвечу\n"
        "• Семейная история: поиск предков по архивам и документам\n"
        "• Сохранение контекста диалога\n\n"
        "Команды:\n"
        "/start - показать это сообщение\n"
        "/help - справка\n"
        "/reset - начать новый диалог\n"
        "/switch - список сессий / переключение\n"
        "/settings - настройки: модель, effort, что присылать после ответа\n"
        "/otp - код для входа в веб-интерфейс\n"
        "/connect - подключить Notion и другие сервисы"
    )
    if is_owner(update.effective_user.id):
        welcome_message += "\n/login - заново войти в Claude\n/usage - расход подписки"
    await update.message.reply_text(welcome_message)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /help command."""
    help_message = (
        "📖 <b>Справка по использованию бота</b>\n\n"
        "<b>Возможности:</b>\n"
        "🔹 Текстовые сообщения, изображения, документы, голосовые\n"
        "🔹 Семейная история: поиск предков по архивам, метрикам и документам "
        "(большие исследования удобнее в веб-интерфейсе — /otp)\n"
        "🔹 Контекст диалога сохраняется в сессии\n"
        "🔹 Созданные Claude файлы отправляются вам\n"
        "🔹 Запросы разрешений и вопросы от Claude — через кнопки\n"
        "🔹 Кнопка «Прекратить» для остановки выполнения\n\n"
        "<b>Команды:</b>\n"
        "/reset — новый диалог (старая сессия сохраняется)\n"
        "/switch — список сессий\n"
        "/switch <code>&lt;id&gt;</code> — переключиться на сессию\n"
        "/settings — настройки: модель, effort, список действий, файлы, расшифровка голосовых\n"
        "/model, /effort — быстро сменить модель или effort\n"
        "/otp — код для входа в веб-интерфейс (те же диалоги в браузере)\n"
        "/connect — подключения: Notion и другие сервисы\n"
        "/help — эта справка"
    )
    if is_owner(update.effective_user.id):
        help_message += ("\n/login — заново войти в Claude (если истекла авторизация)"
                         "\n/usage — расход подписки по людям"
                         "\n/monitor_here — (в группе) слать сюда технические сообщения")
    await update.message.reply_text(help_message, parse_mode="HTML")


# /model and /effort: pref key -> (allowed values, title, hint)
_CHOICES = {
    "model": (MODEL_ALIASES, "Модель", "Каждый вариант — последняя версия своего семейства."),
    "effort": (EFFORT_LEVELS, "Effort", "Чем выше, тем дольше и тщательнее думает."),
}


def _choice_view(user_id: int, key: str):
    values, title, hint = _CHOICES[key]
    current = session_manager.load_prefs(user_id).get(key)
    text = (f"⚙️ <b>{title}</b>: <code>{current or 'по умолчанию'}</code>\n\n{hint}\n"
            f"Можно и текстом: /{key} <code>{values[0]}</code>")

    def label(v):
        return f"✅ {v}" if v == current else v

    row = [InlineKeyboardButton(label(v), callback_data=f"pref_{key}_{v}") for v in values]
    rows = [row[i:i + 3] for i in range(0, len(row), 3)]
    rows.append([InlineKeyboardButton(
        "✅ по умолчанию" if current is None else "по умолчанию",
        callback_data=f"pref_{key}_default",
    )])
    rows.append([InlineKeyboardButton("⬅️ Все настройки", callback_data="set_menu")])
    return text, InlineKeyboardMarkup(rows)


# /settings — что бот присылает в Telegram. Ключ в prefs -> (заголовок, [(значение, подпись)]);
# первое значение — по умолчанию, в prefs его не храним.
_TG_PREFS = {
    "tg_progress": ("⏳ Пока отвечает", [("text", "текст по ходу"), ("timer", "только таймер")]),
    "tg_actions": ("📝 Действия после ответа", [
        ("full", "списком"), ("short", "свёрнуто"), ("off", "не присылать")]),
    "tg_files": ("📎 Файлы хода", [("on", "отдельным сообщением"), ("off", "не присылать")]),
    "tg_voice": ("🎤 Расшифровка голосовых", [("on", "показывать"), ("off", "не показывать")]),
}

_TG_PREFS_HELP = (
    "<b>Пока отвечает</b> — показывать ли текст ответа по мере написания "
    "или только «⏳ Обрабатываю» со временем.\n"
    "<b>Действия</b> — что Claude делал: читал, правил файлы, запускал команды. "
    "«Свёрнуто» — одна строка с кнопкой «Показать».\n"
    "<b>Файлы хода</b> — созданные и изменённые файлы с кнопками скачать. "
    "Если выключить, кнопки файлов останутся под списком действий.\n"
    "<b>Расшифровка голосовых</b> — бот повторяет, что расслышал, чтобы было видно ошибки."
)


def tg_pref(user_id: int, key: str) -> str:
    options = [v for v, _ in _TG_PREFS[key][1]]
    value = session_manager.load_prefs(user_id).get(key)
    return value if value in options else options[0]


def _settings_view(user_id: int):
    prefs = session_manager.load_prefs(user_id)
    model = prefs.get("model") or "по умолчанию"
    effort = prefs.get("effort") or "по умолчанию"
    rows = [[
        InlineKeyboardButton(f"🧠 Модель: {model}", callback_data="set_open_model"),
        InlineKeyboardButton(f"💭 Effort: {effort}", callback_data="set_open_effort"),
    ]]
    for key, (title, options) in _TG_PREFS.items():
        current = tg_pref(user_id, key)
        label = dict(options)[current]
        # кнопка листает варианты по кругу
        rows.append([InlineKeyboardButton(f"{title}: {label}", callback_data=f"set_cycle_{key}")])
    rows.append([
        InlineKeyboardButton("🆕 Новый диалог", callback_data="set_do_reset"),
        InlineKeyboardButton("🗂 Диалоги", callback_data="set_do_switch"),
    ])
    rows.append([InlineKeyboardButton("🔌 Подключения", callback_data="set_do_connect")])
    text = "⚙️ <b>Настройки</b>\n\nНажмите на пункт, чтобы поменять.\n\n" + _TG_PREFS_HELP
    return text, InlineKeyboardMarkup(rows)


async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /settings."""
    text, keyboard = _settings_view(update.effective_user.id)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)


async def settings_button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Кнопки /settings: set_menu, set_open_<model|effort>, set_cycle_<key>."""
    query = update.callback_query
    if not is_allowed(query.from_user.username, query.from_user.id):
        await query.answer("⛔ Доступ запрещён.")
        return
    user_id = query.from_user.id
    data = query.data
    if data.startswith("set_do_"):
        # те же команды, что /reset, /switch, /connect — ответ отдельным сообщением
        command = {"set_do_reset": reset_command, "set_do_switch": switch_command,
                   "set_do_connect": connect_command}.get(data)
        await query.answer()
        if command:
            fake = SimpleNamespace(message=query.message, effective_user=query.from_user)
            await command(fake, SimpleNamespace(args=[]))
        return
    if data.startswith("set_open_") and data[len("set_open_"):] in _CHOICES:
        text, keyboard = _choice_view(user_id, data[len("set_open_"):])
    elif data.startswith("set_cycle_") and data[len("set_cycle_"):] in _TG_PREFS:
        key = data[len("set_cycle_"):]
        options = [v for v, _ in _TG_PREFS[key][1]]
        nxt = options[(options.index(tg_pref(user_id, key)) + 1) % len(options)]
        session_manager.set_pref(user_id, key, None if nxt == options[0] else nxt)
        text, keyboard = _settings_view(user_id)
    else:
        text, keyboard = _settings_view(user_id)
    await query.answer()
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
    except BadRequest:
        pass


async def _choice_command(update: Update, context: ContextTypes.DEFAULT_TYPE, key: str):
    user_id = update.effective_user.id
    values = _CHOICES[key][0]
    if context.args:
        value = context.args[0].lower()
        if value in ("default", "сброс", "reset"):
            session_manager.set_pref(user_id, key, None)
        elif value in values:
            session_manager.set_pref(user_id, key, value)
        else:
            await update.message.reply_text(
                f"❌ Не знаю «{value}». Варианты: {', '.join(values)}, default."
            )
            return
    text, keyboard = _choice_view(user_id, key)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)


async def model_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /model [fable|opus|sonnet|haiku|default]."""
    await _choice_command(update, context, "model")


async def effort_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /effort [low|medium|high|xhigh|max|default]."""
    await _choice_command(update, context, "effort")


async def pref_button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /model and /effort buttons: pref_<key>_<value>."""
    query = update.callback_query
    if not is_allowed(query.from_user.username, query.from_user.id):
        await query.answer("⛔ Доступ запрещён.")
        return
    _, key, value = query.data.split("_", 2)
    if key not in _CHOICES or (value != "default" and value not in _CHOICES[key][0]):
        await query.answer()
        return
    session_manager.set_pref(query.from_user.id, key, None if value == "default" else value)
    await query.answer("Сохранено")
    text, keyboard = _choice_view(query.from_user.id, key)
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
    except BadRequest:
        pass  # pressed the already-selected option


async def reset_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /reset command."""
    user_id = update.effective_user.id

    session = session_manager.reset_session(user_id)

    logger.info(f"Session reset for user {user_id}, new session: {session.session_id}")

    await update.message.reply_text(
        "✅ Начинаем новую сессию!\n"
        f"ID: <code>{session.session_id}</code>\n\n"
        "Предыдущие сессии сохранены — /switch для списка.",
        parse_mode="HTML",
    )


def _render_sessions_page(user_id: int, page: int):
    """
    Render one page of the session list.

    Returns (text, keyboard) or None if the user has no sessions.
    """
    sessions = session_manager.list_sessions(user_id)
    if not sessions:
        return None

    total_pages = max(1, (len(sessions) + SESSIONS_PER_PAGE - 1) // SESSIONS_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    start = page * SESSIONS_PER_PAGE
    chunk = sessions[start:start + SESSIONS_PER_PAGE]

    lines = [f"📋 <b>Ваши сессии</b> ({len(sessions)}) — стр. {page + 1}/{total_pages}\n"]
    for sess, is_active in chunk:
        marker = "▶️ " if is_active else "  "
        created = sess.created_at.strftime("%d.%m %H:%M")
        msg_count = len(sess.messages)
        preview = html_escape(sess.preview())
        short_id = sess.session_id[:8]

        lines.append(
            f"{marker}<code>{short_id}</code>  {created}  ({msg_count} сообщ.)\n"
            f"    {preview}"
        )

    lines.append(
        "\nПереключить: /switch <code>&lt;id&gt;</code> (достаточно первых символов)"
    )

    # Safety net: never exceed Telegram's limit (escaping can inflate previews).
    # Drop whole entries instead of cutting text mid-tag.
    footer = lines.pop()
    while len(lines) > 1 and len("\n".join(lines + [footer])) > TELEGRAM_MAX_MESSAGE_LENGTH:
        lines.pop()
    lines.append(footer)

    text = "\n".join(lines)

    keyboard = None
    if total_pages > 1:
        prev_page = page - 1 if page > 0 else total_pages - 1
        next_page = page + 1 if page < total_pages - 1 else 0
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("◀️", callback_data=f"sw_{prev_page}"),
            InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="sw_noop"),
            InlineKeyboardButton("▶️", callback_data=f"sw_{next_page}"),
        ]])

    return text, keyboard


async def switch_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /switch command — list sessions or switch to one."""
    user_id = update.effective_user.id
    args = context.args  # text after /switch

    if args:
        # Switch to specific session
        target = args[0]
        session = session_manager.switch_session(user_id, target)
        if session:
            preview = session.preview()
            msg_count = len(session.messages)
            await update.message.reply_text(
                f"✅ Переключено на сессию <code>{session.session_id}</code>\n"
                f"Сообщений: {msg_count}\n"
                f"Превью: {html_escape(preview)}",
                parse_mode="HTML",
            )
            await _send_web_recap(update.message, session)
        else:
            await update.message.reply_text(
                f"❌ Сессия с ID <code>{target}</code> не найдена.\n"
                "Используйте /switch без аргументов для списка.",
                parse_mode="HTML",
            )
        return

    # List all sessions (paginated)
    rendered = _render_sessions_page(user_id, 0)

    if rendered is None:
        await update.message.reply_text("Нет сохранённых сессий.")
        return

    text, keyboard = rendered
    await update.message.reply_text(
        text,
        parse_mode="HTML",
        reply_markup=keyboard,
    )


async def switch_page_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle pagination buttons of the /switch session list."""
    query = update.callback_query
    await query.answer()

    payload = query.data.split("_", 1)[1]
    if payload == "noop":
        return

    try:
        page = int(payload)
    except ValueError:
        return

    rendered = _render_sessions_page(query.from_user.id, page)
    if rendered is None:
        await query.edit_message_text("Нет сохранённых сессий.")
        return

    text, keyboard = rendered
    try:
        await query.edit_message_text(
            text,
            parse_mode="HTML",
            reply_markup=keyboard,
        )
    except BadRequest as e:
        # Ignore "message is not modified" when the page didn't change
        if "not modified" not in str(e).lower():
            raise


def _web_recap(session):
    """Сводка того, что писали в этот диалог из веба, пока бот его не видел.

    Возвращает (html, keyboard) или None. tg_synced — сколько сообщений
    истории уже «видел» чат; его ставит веб при первом своём сообщении и бот
    после каждого обмена.
    """
    synced = session.extra.get("tg_synced")
    if synced is None or synced >= len(session.messages):
        return None
    new = session.messages[synced:]
    web_user = [m for m in new if m.get("role") == "user"
                and (m.get("metadata") or {}).get("source") == "web"]
    if not web_user:
        return None
    tail = new[-4:]
    more = ", вот последние" if len(new) > len(tail) else ""
    lines = [f"🌐 <b>Пока ты был в вебе</b> ({len(web_user)} сообщ.{more}):\n"]
    for m in tail:
        meta = m.get("metadata") or {}
        text = meta.get("text") if m.get("role") == "user" and "text" in meta else m.get("content", "")
        text = " ".join((text or "").split())
        if not text:
            text = "(работал с файлами)" if meta.get("blocks") else "…"
        if len(text) > 220:
            text = text[:217] + "…"
        who = "Ты" if m.get("role") == "user" else "Claude"
        lines.append(f"<b>{who}:</b> {html_escape(text)}")
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(
        "Открыть в вебе", url=f"{settings.web_public_url}#{session.session_id}")]])
    return "\n".join(lines), keyboard


async def _send_web_recap(message: Message, session) -> None:
    recap = _web_recap(session)
    if recap is None:
        return
    text, keyboard = recap
    try:
        await _reply_with_retry(message, text, parse_mode="HTML", reply_markup=keyboard,
                                disable_web_page_preview=True)
    except Exception as e:
        logger.warning(f"Failed to send web recap: {e}")
    session.extra["tg_synced"] = len(session.messages)
    session_manager.save_session(session)


async def _handle_claude_request(
    update: Update,
    status_message: Message,
    stop_event: asyncio.Event,
    user_message: str,
    continue_session: bool,
    user_id: int,
    session,
    empty_response_text: str = "✅ Claude выполнил команду без текстового ответа.",
):
    """Занять диалог (его может держать веб), показать сводку из веба и выполнить запрос."""
    from src.ops import usage
    stop_text = usage.guard(get_profile(update.effective_user.username, update.effective_user.id))
    if stop_text:
        try:
            await status_message.delete()
        except Exception:
            pass
        await _reply_with_retry(update.message, stop_text)
        return
    sid = session.session_id
    if not await busy.acquire_for_telegram(sid):
        try:
            await status_message.delete()
        except Exception:
            pass
        await _reply_with_retry(
            update.message,
            "🌐 Этот диалог сейчас отвечает в веб-интерфейсе. Дождись ответа там "
            "или начни новый диалог: /reset",
        )
        return
    try:
        # пока ждали, веб мог дописать историю — берём свежую
        session = session_manager.load_session(user_id, sid) or session
        continue_session = continue_session or len(session.messages) > 0
        await _send_web_recap(update.message, session)
        # сообщение — в историю сразу, а не вместе с ответом: открытый веб покажет его тут же
        session.add_message("user", user_message)
        session_manager.save_session(session)
        busy.notify_web(sid, "user", session.messages[-1])
        await _handle_claude_request_locked(
            update, status_message, stop_event, user_message, continue_session,
            user_id, session, empty_response_text,
        )
    finally:
        busy.release_telegram(sid)
        last = session.messages[-1] if session.messages else None
        busy.notify_web(sid, "done", last if last and last.get("role") == "assistant" else None)


async def _handle_claude_request_locked(
    update: Update,
    status_message: Message,
    stop_event: asyncio.Event,
    user_message: str,
    continue_session: bool,
    user_id: int,
    session,
    empty_response_text: str,
):
    """Common logic for handling a Claude request with permissions and HTML formatting."""
    perm_request_ids = set()
    question_request_ids = set()

    pre_approved = session.approved_tools | session_manager.load_always_approved(user_id)
    profile = get_profile(update.effective_user.username, update.effective_user.id)
    prefs = session_manager.load_prefs(user_id)

    streaming_callback = create_streaming_callback(
        status_message, stop_event, timer_only=tg_pref(user_id, "tg_progress") == "timer")
    permission_callback = create_permission_callback(
        update.message.chat,
        update.message.message_id,
        perm_request_ids,
        session,
        user_id,
    )
    question_callback = create_question_callback(
        update.message.chat,
        update.message.message_id,
        question_request_ids,
    )

    if not profile.is_owner:
        _guest_runs[id(stop_event)] = (stop_event, update.message)
    try:
        response = await execute_claude(
            message=user_message,
            session_id=session.session_id,
            user_id=user_id,
            continue_session=continue_session,
            on_output_update=streaming_callback,
            stop_event=stop_event,
            on_permission_request=permission_callback,
            on_question=question_callback,
            pre_approved_tools=pre_approved or None,
            profile=profile,
            model=prefs.get("model"),
            effort=prefs.get("effort"),
            mcp_confirm=create_mcp_confirm(update.message.chat, update.message.message_id, perm_request_ids),
        )

        logger.info(f"execute_claude returned: error={response.error!r}, text_len={len(response.text or '')}, files={len(response.created_files)}")

        # Always delete the streaming status message and send final as new message
        try:
            await status_message.delete()
            logger.debug("Status message deleted")
        except Exception as e:
            logger.debug(f"Could not delete status message: {e}")

        if is_auth_error(response.error):
            from src.ops import monitor
            await monitor.notify(f"🔐 Claude CLI разлогинился ({update.effective_user.full_name}): "
                                 f"{(response.error or '')[:200]}\nВойти заново — /login в личке с ботом.",
                                 key="auth", cooldown=3600)
            if profile.is_owner:
                await _offer_login(update.message, response.error)
            else:
                # one CLI login serves everyone; only the owner may redo it
                await _reply_with_retry(
                    update.message,
                    "🔐 У бота слетела авторизация в Claude. Попроси владельца бота нажать /login.",
                )
            return

        if response.error and response.error != "Остановлено пользователем":
            error_msg = f"❌ Ошибка при выполнении Claude:\n\n{response.error}"
            await _reply_with_retry(update.message, error_msg)
            return

        if response.error == "Остановлено пользователем":
            if response.text and response.text.strip():
                await send_response_html(update, response.text)
            else:
                await _reply_with_retry(update.message, "🛑 Выполнение остановлено.")
            return

        # файлы хода — в историю: веб покажет их в сообщении и в панели «Файлы диалога»
        turn_files = [str(f) for f in _sendable(update, response.created_files)]
        session.add_message("assistant", response.text,  # сообщение пользователя записано в начале
                            {"files": turn_files} if turn_files else None)
        session.extra["tg_synced"] = len(session.messages)
        session_manager.save_session(session)

        if response.text and response.text.strip():
            logger.info(f"Sending response to user ({len(response.text)} chars)")
            await send_response_html(update, response.text)
            logger.info("Response sent successfully")
        else:
            logger.info("Empty response, sending placeholder")
            await _reply_with_retry(update.message, empty_response_text)

        await send_created_files(update, response.created_files)
        # без отдельного списка файлов их кнопки остаются хотя бы под действиями
        files_shown = tg_pref(user_id, "tg_files") != "off"
        await send_tool_activity_log(update, response.tool_actions,
                                     skip=response.created_files if files_shown else ())
        logger.info("_handle_claude_request complete")
    finally:
        _guest_runs.pop(id(stop_event), None)
        for rid in perm_request_ids:
            permission_manager.cancel(rid)
        for rid in question_request_ids:
            question_manager.cancel(rid)


async def _start_processing(update: Update, status_text: str) -> tuple[Message, asyncio.Event]:
    """Send a status message with a stop button and register a stop event.

    Returns (status_message, stop_event). The caller must remove stop_event
    from active_stop_events in a finally block:
        finally: active_stop_events.pop((status_message.chat_id, status_message.message_id), None)
    """
    # Send status with a temporary callback_data — we don't know message_id yet.
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("🛑 Прекратить", callback_data="stop_temp")
    ]])
    status_message = await update.message.reply_text(status_text, reply_markup=keyboard)

    stop_event = asyncio.Event()
    active_stop_events[(status_message.chat_id, status_message.message_id)] = stop_event

    # Update keyboard to the real message ID so stop_button_callback can find the event.
    await status_message.edit_reply_markup(reply_markup=InlineKeyboardMarkup([[
        InlineKeyboardButton("🛑 Прекратить", callback_data=f"stop_{status_message.message_id}")
    ]]))
    return status_message, stop_event


async def _offer_login(message: Message, reason: Optional[str] = None):
    """Start `claude auth login` and send the user the OAuth link."""
    try:
        url = await login_flow.start()
    except Exception as e:
        logger.error(f"Could not start Claude login: {e}", exc_info=True)
        await _reply_with_retry(
            message,
            f"❌ Claude не авторизован, и запустить вход не удалось:\n\n{reason or ''}\n\n{e}",
        )
        return
    header = f"🔐 Claude не авторизован: <i>{html_escape(reason)}</i>\n\n" if reason else "🔐 Вход в Claude\n\n"
    await _reply_with_retry(
        message,
        header
        + f'1. Откройте <a href="{html_escape(url)}">ссылку для входа</a> и подтвердите доступ.\n'
        "2. Скопируйте код со страницы и пришлите его сюда следующим сообщением.\n\n"
        "/cancel_login — отменить вход.",
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


async def otp_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /otp: одноразовый код для входа в веб-интерфейс, с отсчётом на кнопке."""
    msg = await update.message.reply_text("🔐 …")
    await _issue_otp(update.effective_user, msg)


_OTP_FINAL = {
    "used": "✅ Код использован — вход выполнен.",
    "replaced": "↪️ Код заменён новым.",
    "burned": "🚫 Код сгорел: слишком много неверных попыток.",
    "expired": "⌛ Код истёк.",
}


def _otp_keyboard(left: Optional[int] = None) -> InlineKeyboardMarkup:
    site = "Открыть сайт" if left is None else f"Открыть сайт · {left // 60}:{left % 60:02d}"
    row = [InlineKeyboardButton(site, url=settings.web_public_url)]
    if left is None:
        row.append(InlineKeyboardButton("🔄 Выдать новый пароль", callback_data="otp_new"))
    return InlineKeyboardMarkup([row])


async def _issue_otp(user, msg: Message) -> None:
    """Выдать код в это сообщение и вести на нём отсчёт, пока код жив."""
    profile = get_profile(user.username, user.id)
    code = web_auth.issue_code(user.id, profile.username)
    serial = web_auth.last_serial()
    expires = time.time() + web_auth.CODE_TTL
    text = (f"🔐 Код для входа в веб-интерфейс:\n\n<b>{code}</b>\n\n"
            "Нажми эти эмодзи по порядку на странице входа. Код одноразовый; "
            "новый /otp отменяет прежний. Никому его не пересылай.")
    await msg.edit_text(text, parse_mode="HTML", reply_markup=_otp_keyboard(_otp_step(web_auth.CODE_TTL)))
    asyncio.create_task(_otp_countdown(msg, code, serial, expires))


def _otp_step(left: int) -> int:
    """Остаток вверх до кратного 15 с: не показывать 0:00, пока код ещё жив."""
    return -(-left // 15) * 15


async def _otp_countdown(msg: Message, code: str, serial: int, expires: float) -> None:
    """Каждые 15 с — остаток на кнопке; кончился код — зачеркнуть и предложить новый.

    Шаг 15 с: чаще править одно сообщение Telegram не любит (лимиты на edit).
    """
    shown = _otp_step(web_auth.CODE_TTL)
    try:
        while True:
            await asyncio.sleep(2)
            state = web_auth.code_state(serial)
            left = max(0, int(expires - time.time()))
            if state != "active" or left <= 0:
                break
            step = _otp_step(left)
            if step != shown:
                shown = step
                try:
                    await msg.edit_reply_markup(reply_markup=_otp_keyboard(step))
                except BadRequest:
                    pass
        final = _OTP_FINAL.get(state if state != "active" else "expired")
        await msg.edit_text(f"🔐 Код для входа в веб-интерфейс:\n\n<s>{code}</s>\n\n{final}",
                            parse_mode="HTML",
                            reply_markup=None if state == "used" else _otp_keyboard())
    except Exception as e:
        logger.warning(f"OTP countdown failed: {e}")


async def otp_new_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Кнопка «Выдать новый пароль» под истёкшим кодом."""
    query = update.callback_query
    if not is_allowed(query.from_user.username, query.from_user.id):
        await query.answer("⛔ Доступ запрещён.")
        return
    await query.answer()
    await _issue_otp(query.from_user, query.message)


async def usage_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /usage (владелец): загрузка окон лимита и расход за 7 дней по людям."""
    from src.ops import usage
    rep = usage.report(7)
    lines = ["📊 <b>Подписка Claude</b>"]
    for name, w in rep["windows"].items():
        lines.append(f"• {usage.WINDOW_TITLES.get(name, name)}: <b>{w['utilization']:.0%}</b>, "
                     f"сброс через {usage._fmt_left(w['resets_at'])}")
    if not rep["windows"]:
        lines.append("• загрузка окон появится после первого ответа")
    lines.append("\n<b>За 7 дней</b> (токены · ответов · по ценам API):")
    for u, t in sorted(rep["totals"].items(), key=lambda x: -x[1]["cost"]):
        lines.append(f"• {html_escape(rep['labels'].get(u, u))}: {t['tokens'] / 1000:.0f} тыс · {t['turns']} · ${t['cost']:.2f}")
    if not rep["totals"]:
        lines.append("• пока пусто")
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("График в вебе", url=settings.web_public_url)]])
    await update.message.reply_text("\n".join(lines), parse_mode="HTML", reply_markup=keyboard)


async def monitor_here_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /monitor_here (владелец, в нужном чате): сюда идут технические сообщения."""
    from src.ops import monitor
    chat = update.effective_chat
    if chat.type == "private":
        await update.message.reply_text("Напиши эту команду в чате, куда слать мониторинг (в группе).")
        return
    monitor.set_chat(chat.id, chat.title or "")
    await update.message.reply_text(
        "✅ Сюда буду слать технические сообщения: падения сервисов и сайта, перезагрузки "
        "сервера, слетевший вход Claude, лимиты подписки и заявки на доступ к боту.")


async def connect_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /connect: подключения к внешним сервисам — через веб (там OAuth)."""
    from src.connect import oauth
    rows = []
    for s in oauth.status(update.effective_user.id):
        mark = "⚠️ нужно переподключить" if s["broken"] else ("✅ подключён" if s["connected"] else "не подключён")
        rows.append(f"• {s['title']} — {mark}")
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(
        "Открыть «Подключения»", url=settings.web_public_url + "#connections")]])
    await update.message.reply_text(
        "🔌 Подключения\n\n" + "\n".join(rows) +
        "\n\nПодключать и отключать — на сайте (нужен вход через сервис). Для входа на сайт "
        "— /otp. Изменения в документах Claude будет делать только после твоего «Разрешить».",
        reply_markup=keyboard,
    )


async def login_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /login command: re-authorize the Claude CLI."""
    await _offer_login(update.message)


async def cancel_login_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /cancel_login command."""
    login_flow.cancel()
    await update.message.reply_text("Вход отменён.")


async def login_code_handler(update: Update) -> bool:
    """Treat the message as an OAuth code if a login is pending. Returns True if handled."""
    if not login_flow.awaiting_code or not is_owner(update.effective_user.id):
        return False
    await update.message.chat.send_action("typing")
    ok, detail = await login_flow.submit(update.message.text)
    if ok:
        await update.message.reply_text(
            f"✅ Claude снова авторизован{f' ({detail})' if detail else ''}. Повторите последний запрос."
        )
    else:
        await update.message.reply_text(f"❌ Вход не удался:\n{detail}\n\n/login — попробовать снова.")
    return True


async def text_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle text messages."""
    # Check if this message is a free-text answer to a question "Other" option
    handled = await question_text_handler(update, context)
    if handled:
        return

    # Check if this message is the OAuth code for a pending Claude login
    if await login_code_handler(update):
        return

    user_id = update.effective_user.id
    user_message = update.message.text

    logger.info(f"Received message from user {user_id}: {user_message[:100]}...")

    user_lock = _get_user_lock(user_id)
    queued = user_lock.locked()
    if queued:
        # Claude ещё отвечает на прошлое: в бота дописать по ходу нельзя (CLI запускается
        # на каждое сообщение), поэтому очередь — и все дописанные подряд тексты одним ходом
        _queued_texts.setdefault(user_id, []).append(user_message)
        await update.message.reply_text("📥 Принял — отвечу сразу после текущего ответа.")

    async with user_lock:
        if queued:
            texts = _queued_texts.pop(user_id, [])
            if not texts:  # их уже забрал предыдущий ждущий
                return
            user_message = "\n\n".join(texts)
        await update.message.chat.send_action("typing")
        status_message, stop_event = await _start_processing(update, "⏳ Обрабатываю запрос...")

        try:
            session = session_manager.get_session(user_id)
            continue_session = len(session.messages) > 0

            await _handle_claude_request(
                update, status_message, stop_event,
                user_message, continue_session, user_id, session,
            )

        except Exception as e:
            logger.error(f"Error handling text message: {e}", exc_info=True)
            try:
                await _reply_with_retry(update.message, "❌ Произошла ошибка при обработке сообщения.")
            except Exception:
                pass
        finally:
            active_stop_events.pop((status_message.chat_id, status_message.message_id), None)


async def photo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle photo messages."""
    user_id = update.effective_user.id
    caption = update.message.caption or "Посмотри на это изображение"

    logger.info(f"Received photo from user {user_id}")

    user_lock = _get_user_lock(user_id)
    if user_lock.locked():  # ждём своей очереди, а не выбрасываем сообщение
        await update.message.reply_text("📥 Принял — отвечу сразу после текущего ответа.")

    async with user_lock:
        await update.message.chat.send_action("typing")
        status_message, stop_event = await _start_processing(update, "⏳ Обрабатываю изображение...")

        try:
            photo = update.message.photo[-1]
            file_path = await download_photo(photo, user_id)
            if not file_path:
                await update.message.reply_text("❌ Не удалось скачать изображение")
                return

            workspace_path = copy_to_workspace(
                file_path, user_id, get_profile(update.effective_user.username, update.effective_user.id)
            )
            if not workspace_path:
                await update.message.reply_text("❌ Не удалось скопировать изображение в рабочую директорию")
                return

            session = session_manager.get_session(user_id)
            claude_message = f"{caption}\n\nФайл изображения: {workspace_path.name}"
            continue_session = len(session.messages) > 0

            await _handle_claude_request(
                update, status_message, stop_event,
                claude_message, continue_session, user_id, session,
                empty_response_text="✅ Claude обработал изображение.",
            )

        except Exception as e:
            logger.error(f"Error handling photo: {e}", exc_info=True)
            try:
                await _reply_with_retry(update.message, "❌ Произошла ошибка при обработке изображения.")
            except Exception:
                pass
        finally:
            active_stop_events.pop((status_message.chat_id, status_message.message_id), None)


async def document_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle document messages."""
    user_id = update.effective_user.id
    caption = update.message.caption or "Посмотри на этот документ"

    logger.info(f"Received document from user {user_id}: {update.message.document.file_name}")

    user_lock = _get_user_lock(user_id)
    if user_lock.locked():  # ждём своей очереди, а не выбрасываем сообщение
        await update.message.reply_text("📥 Принял — отвечу сразу после текущего ответа.")

    async with user_lock:
        await update.message.chat.send_action("typing")
        status_message, stop_event = await _start_processing(update, "⏳ Обрабатываю документ...")

        try:
            try:
                file_path = await download_document(update.message.document, user_id)
            except FileTooBig as e:
                limit = settings.max_download_mb
                await _reply_with_retry(
                    update.message,
                    f"❌ Файл {human_size(e.size_bytes)} — больше предела в {limit} МБ.\n"
                    "Telegram не отдаёт боту файлы больше 20 МБ через облачный Bot API; "
                    "чтобы принимать до 50 МБ, нужен локальный Bot API сервер."
                )
                return
            if not file_path:
                await update.message.reply_text("❌ Не удалось скачать документ")
                return

            workspace_path = copy_to_workspace(
                file_path, user_id, get_profile(update.effective_user.username, update.effective_user.id)
            )
            if not workspace_path:
                await update.message.reply_text("❌ Не удалось скопировать документ в рабочую директорию")
                return

            session = session_manager.get_session(user_id)
            claude_message = f"{caption}\n\nФайл документа: {workspace_path.name}"
            continue_session = len(session.messages) > 0

            await _handle_claude_request(
                update, status_message, stop_event,
                claude_message, continue_session, user_id, session,
                empty_response_text="✅ Claude обработал документ.",
            )

        except Exception as e:
            logger.error(f"Error handling document: {e}", exc_info=True)
            try:
                await _reply_with_retry(update.message, "❌ Произошла ошибка при обработке документа.")
            except Exception:
                pass
        finally:
            active_stop_events.pop((status_message.chat_id, status_message.message_id), None)


async def voice_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Голосовое, кружок или аудиофайл: расшифровать (Groq Whisper) и передать Claude."""
    from src.media import transcribe
    msg = update.message
    user_id = update.effective_user.id
    media = msg.voice or msg.video_note or msg.audio
    if not transcribe.available():
        await msg.reply_text("🎤 Голосовые пока не принимаю — напишите, пожалуйста, текстом.")
        return
    user_lock = _get_user_lock(user_id)
    if user_lock.locked():  # ждём своей очереди, а не выбрасываем сообщение
        await msg.reply_text("📥 Принял — отвечу сразу после текущего ответа.")

    async with user_lock:
        await msg.chat.send_action("typing")
        status_message, stop_event = await _start_processing(update, "🎤 Расшифровываю…")
        try:
            if media.file_size and media.file_size > transcribe.MAX_BYTES:
                await status_message.edit_text("❌ Запись слишком длинная (больше 25 МБ).")
                return
            file = await media.get_file()
            data = bytes(await file.download_as_bytearray())
            name = getattr(media, "file_name", None) or ("voice.ogg" if msg.voice else "audio.mp4")
            try:
                text = await transcribe.transcribe(data, name, update.effective_user.language_code, user_id)
            except transcribe.TranscribeError as e:
                from src.ops import monitor
                await monitor.notify(f"🎤 Распознавание не сработало: {e}", key="stt", cooldown=1800)
                await status_message.edit_text(f"❌ Не получилось расшифровать: {e}")
                return
            if not text:
                await status_message.edit_text("🎤 Не расслышал слов — попробуйте ещё раз или напишите текстом.")
                return
            # показать, что понято: если ошибся — человек увидит сразу
            if tg_pref(user_id, "tg_voice") != "off":
                shown = text if len(text) <= 3500 else text[:3500] + "…"
                await msg.reply_text(f"🎤 «{shown}»")
            if msg.audio:
                claude_message = f"Расшифровка аудиофайла {name}:\n\n{text}"
                if msg.caption:
                    claude_message = f"{msg.caption}\n\n{claude_message}"
            else:
                claude_message = text
            await status_message.edit_text("⏳ Обрабатываю запрос...", reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🛑 Прекратить", callback_data=f"stop_{status_message.message_id}")]]))
            session = session_manager.get_session(user_id)
            await _handle_claude_request(
                update, status_message, stop_event,
                claude_message, len(session.messages) > 0, user_id, session,
            )
        except Exception as e:
            logger.error(f"Error handling voice: {e}", exc_info=True)
            try:
                await _reply_with_retry(msg, "❌ Произошла ошибка при обработке голосового.")
            except Exception:
                pass
        finally:
            active_stop_events.pop((status_message.chat_id, status_message.message_id), None)

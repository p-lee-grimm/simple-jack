"""Живой процесс Claude CLI на диалог веб-интерфейса.

В отличие от бота (`claude -p` на каждое сообщение, разрешения задним числом
через permission_denials и перезапуск), здесь процесс живёт весь разговор:

  * сообщения пишутся в stdin как stream-json — отправленное посреди ответа
    Claude подхватывает на ближайшей границе инструмента, в том же ходе;
  * разрешения и AskUserQuestion приходят как control_request can_use_tool
    (--permission-prompt-tool stdio) и ждут ответа из браузера, ход не рвётся;
  * «Стоп» — control_request interrupt, процесс остаётся жив;
  * текст идёт дельтами (--include-partial-messages).

После ответа процесс ещё web_idle_seconds ждёт следующего сообщения, потом
закрывается (каждый — ~250 МБ). Диалог тот же session_id, что видит бот, так
что контекст общий; история пишется в тот же data/sessions/user_<id>/<sid>.json
с metadata.source="web" (бот по ней показывает сводку, см. handlers._web_recap).
"""

import asyncio
import json
import os
import re
import signal
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from config.settings import settings
from src.bot.users import UserProfile, kill_all_processes
from src.claude import busy
from src.claude.auth_flow import is_auth_error
from src.claude.executor import _base_cmd, SAFE_TOOLS, AUTO_APPROVED_TOOLS
from src.claude import workspace_snapshot
from src.claude.session_manager import session_manager, Session
from src.connect import gateway
from src.ops import monitor, usage
from src.web import push
from src.utils.logger import setup_logger

logger = setup_logger(__name__)
_IMAGE_RE = re.compile(r"\.(png|jpe?g|gif|webp)$", re.I)  # как INLINE_IMAGES в server.py

PERMISSION_TIMEOUT = 30 * 60
TOOL_DETAIL_MAX = 2000
TOOL_RESULT_MAX = 1500


class Busy(Exception):
    """Диалог сейчас нельзя трогать (занят ботом / нет свободных слотов)."""


def tool_summary(name: str, inp: Dict[str, Any]) -> str:
    if name == "Bash":
        return inp.get("description") or inp.get("command", "")[:120]
    if name in ("Read", "Write", "Edit", "NotebookEdit"):
        return inp.get("file_path") or inp.get("notebook_path", "")
    if name in ("Glob", "Grep"):
        p = inp.get("pattern", "")
        return f"{p} в {inp['path']}" if inp.get("path") else p
    if name in ("Task", "Agent"):
        return inp.get("description", "подзадача")
    if name == "WebFetch":
        return inp.get("url", "")
    if name == "WebSearch":
        return inp.get("query", "")
    if name == "TodoWrite":
        return f"{len(inp.get('todos', []))} пунктов"
    for v in inp.values():
        if isinstance(v, str) and v:
            return v[:120]
    return ""


def tool_detail(name: str, inp: Dict[str, Any]) -> str:
    if name == "Bash":
        text = inp.get("command", "")
    elif name == "Edit":
        text = f"- {inp.get('old_string', '')}\n+ {inp.get('new_string', '')}"
    elif name == "Write":
        text = inp.get("content", "")
    elif name == "TodoWrite":
        marks = {"completed": "☑", "in_progress": "▸"}
        text = "\n".join(f"{marks.get(t.get('status'), '☐')} {t.get('content', '')}"
                         for t in inp.get("todos", []))
    else:
        text = json.dumps(inp, ensure_ascii=False, indent=1)
    return text if len(text) <= TOOL_DETAIL_MAX else text[:TOOL_DETAIL_MAX] + "\n…"


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = "\n".join(b.get("text", "") if b.get("type") == "text" else f"[{b.get('type')}]"
                         for b in content if isinstance(b, dict))
    else:
        text = ""
    return text if len(text) <= TOOL_RESULT_MAX else text[:TOOL_RESULT_MAX] + "\n…"


def _activity_for_tool(name: str, inp: Dict[str, Any]) -> str:
    verbs = {"Bash": "Выполняет команду", "Read": "Читает", "Write": "Пишет файл",
             "Edit": "Правит", "Glob": "Ищет файлы", "Grep": "Ищет в файлах",
             "WebSearch": "Ищет в интернете", "WebFetch": "Открывает страницу",
             "Task": "Запустил подзадачу", "Agent": "Запустил подзадачу"}
    s = tool_summary(name, inp)
    return f"{verbs.get(name, name)}: {s}" if s else verbs.get(name, name)


class Conversation:
    """Состояние одного диалога для веба: процесс, подписчики, текущий ход."""

    def __init__(self, user_id: int, profile: UserProfile, sid: str):
        self.user_id = user_id
        self.profile = profile
        self.sid = sid
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.proc_prefs: tuple = (None, None)
        self.state = "idle"  # idle | running
        self.activity = ""
        self.turn_started: Optional[float] = None
        self.blocks: List[Dict[str, Any]] = []  # текущий кусок ответа: text / tool
        self.files: List[str] = []
        self.pending: Dict[str, Dict[str, Any]] = {}  # id -> permission/question
        self._waiters: Dict[str, asyncio.Future] = {}
        self.subscribers: Set[asyncio.Queue] = set()
        self.approved: Set[str] = set()
        self._delta_seen = False
        self._interrupting = False
        self._stderr: List[str] = []
        self._tasks: List[asyncio.Task] = []
        self._idle_task: Optional[asyncio.Task] = None
        self._snap: Optional[workspace_snapshot.Snapshot] = None  # папка на начало хода
        self._starting = asyncio.Lock()
        self._mcp: Optional[gateway.Run] = None
        self._last_text = ""
        self.suggestion = ""  # подсказка CLI, что написать дальше (--prompt-suggestions)
        self.last_used = time.time()

    # --- рассылка ---

    def _emit(self, event: Dict[str, Any]) -> None:
        for q in list(self.subscribers):
            if q.qsize() > 2000:  # клиент не читает — отключаем, он переподключится
                self.subscribers.discard(q)
                q.put_nowait(None)
                continue
            q.put_nowait(event)

    def _set_state(self, state: str, activity: str = "") -> None:
        if state == "running" and self.state != "running":
            self.turn_started = time.time()
        self.state = state
        self.activity = activity
        self._emit({"type": "state", "state": state, "activity": activity,
                    "started": self.turn_started})

    def _set_suggestion(self, text: str) -> None:
        if text != self.suggestion:
            self.suggestion = text
            self._emit({"type": "suggestion", "text": text})

    def _set_activity(self, activity: str) -> None:
        if activity != self.activity:
            self.activity = activity
            self._emit({"type": "activity", "activity": activity})

    def snapshot(self) -> Dict[str, Any]:
        session = session_manager.load_session(self.user_id, self.sid)
        return {
            "type": "snapshot",
            "id": self.sid,
            "title": session.preview() if session else "",
            "messages": [render_message(m) for m in (session.messages if session else [])],
            "state": self.state,
            "activity": self.activity,
            "started": self.turn_started,
            "blocks": self.blocks,
            "pending": list(self.pending.values()),
            "telegram_busy": self.sid in busy.telegram_busy,
            "suggestion": self.suggestion,
        }

    # --- история в общем файле сессии ---

    def _mutate(self, fn) -> Session:
        session = session_manager.load_session(self.user_id, self.sid)
        if session is None:
            raise Busy("Диалог удалён")
        fn(session)
        session_manager.save_session(session)
        return session

    def _flush(self) -> None:
        """Сохранить накопленный кусок ответа отдельным сообщением assistant."""
        if not self.blocks:
            return
        blocks, files = self.blocks, self.files
        self.blocks, self.files = [], []
        if not self.profile.is_owner:  # гостю — только то, что правда в его папке
            files = [f for f in files if self.profile.contains(Path(f))]
        text ="\n\n".join(b["text"].strip() for b in blocks if b["type"] == "text" and b["text"].strip())
        meta = {"source": "web", "blocks": blocks}
        if files:
            meta["files"] = files

        def add(s: Session):
            s.add_message("assistant", text, meta)
        try:
            session = self._mutate(add)
        except Busy:
            return
        self._emit({"type": "flushed", "message": render_message(session.messages[-1])})
        if text:
            self._last_text = text

    # --- процесс ---

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def _ensure_process(self) -> None:
        async with self._starting:
            prefs = session_manager.load_prefs(self.user_id)
            want = (prefs.get("model"), prefs.get("effort"))
            # во время хода не перезапускаем: новая модель вступит после ответа (см. _on_result)
            if self.alive and (self.proc_prefs == want or self.state == "running"):
                return
            if self.alive:  # модель/effort сменили, пока процесс простаивал
                await self.close()
            await _make_room(self)
            session = session_manager.load_session(self.user_id, self.sid)
            if session is None:
                raise Busy("Диалог удалён")
            resume = session.extra.get("cli_started") or any(
                m.get("role") == "assistant" for m in session.messages)
            self.approved = set(AUTO_APPROVED_TOOLS)
            if self.profile.is_owner:
                self.approved |= session.approved_tools | session_manager.load_always_approved(self.user_id)
            cmd = _base_cmd(self.profile, want[0], want[1], live=True)
            # Подсказка продолжения, как в консольном Claude: CLI шлёт prompt_suggestion после ответа
            # (не раньше второго ответа в диалоге). Без CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION=1 CLI
            # их глушит, если прошлые подсказки не брали; гостям переменную ставит guest-claude.
            cmd += ["--prompt-suggestions"]
            self._mcp = await gateway.open_run(self.user_id, self.profile, self._confirm_mcp)
            cmd += self._mcp.args
            if self.profile.is_owner:
                allowed = SAFE_TOOLS | (self.approved - AUTO_APPROVED_TOOLS) | set(self._mcp.allowed_tools)
                cmd += ["--allowedTools", ",".join(allowed)]
            cmd += ["--resume", self.sid] if resume else ["--session-id", self.sid]
            self.profile.workspace_dir.mkdir(parents=True, exist_ok=True)
            logger.info(f"Web: starting live CLI for user {self.user_id}, session {self.sid}, "
                        f"model={want[0] or 'default'}, effort={want[1] or 'default'}, resume={bool(resume)}")
            self._stderr = []
            self.proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=str(self.profile.workspace_dir),
                env={**os.environ, "CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION": "1"},
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, limit=16 * 1024 * 1024,
                start_new_session=True,
            )
            self.proc_prefs = want
            proc = self.proc
            self._tasks = [asyncio.create_task(self._read_stdout(proc)),
                           asyncio.create_task(self._read_stderr(proc))]
            await self._write({"type": "control_request", "request_id": f"init_{uuid.uuid4().hex[:8]}",
                               "request": {"subtype": "initialize", "hooks": None}})

    async def _write(self, obj: Dict[str, Any]) -> None:
        if not self.alive:
            return
        try:
            self.proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode())
            await self.proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as e:
            logger.warning(f"Web: stdin closed for {self.sid}: {e}")

    async def _read_stderr(self, proc) -> None:
        while True:
            line = await proc.stderr.readline()
            if not line:
                return
            self._stderr = (self._stderr + [line.decode("utf-8", "replace")])[-40:]

    async def _read_stdout(self, proc) -> None:
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                try:
                    await self._handle(ev)
                except Exception as e:
                    logger.error(f"Web: failed to handle CLI event {ev.get('type')}: {e}", exc_info=True)
        finally:
            await proc.wait()
            if proc is self.proc:
                await self._on_exit(proc.returncode)

    async def _confirm_mcp(self, item: Dict[str, Any]) -> Optional[str]:
        """Шлюз спрашивает про запись во внешний сервис — карточка в этом диалоге."""
        return await self._ask("permission", {"tool": item["tool"], "summary": item["summary"],
                                              "detail": item["detail"], "levels": ["once", "session", "deny"]})

    async def _on_exit(self, code: int) -> None:
        if self._mcp is not None:
            await self._mcp.close()
            self._mcp = None
        was_running = self.state == "running"
        self._fail_pending()
        self._flush()
        self.proc = None
        if was_running:
            err = "".join(self._stderr).strip()[-800:]
            msg = (f"Процесс Claude завершился (код {code})" + (f":\n{err}" if err else "")
                   if not self._interrupting else "")
            if code == -9 and not self._interrupting:
                msg = "Процесс Claude убит — похоже, на сервере кончилась память"
            if msg:
                self._emit({"type": "error", "text": msg})
                await monitor.notify(f"⚠️ Веб: процесс Claude у {self.profile.display} упал посреди ответа "
                                     f"(код {code}).\n{msg[-400:]}", key=f"web-exit:{code}", cooldown=900)
            self._emit({"type": "turn_end", "stopped": self._interrupting})
        self._interrupting = False
        self._set_state("idle")
        logger.info(f"Web: live CLI for {self.sid} exited with {code}")

    async def close(self) -> None:
        """Мягко закрыть процесс (EOF в stdin), при упрямстве — убить."""
        proc = self.proc
        if proc is None or proc.returncode is not None:
            return
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            await asyncio.wait_for(proc.wait(), 10)
        except asyncio.TimeoutError:
            self._terminate(proc)
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except asyncio.TimeoutError:
                pass
        for t in self._tasks:
            try:
                await asyncio.wait_for(t, 5)
            except (asyncio.TimeoutError, Exception):
                pass

    def _terminate(self, proc) -> None:
        try:
            if self.profile.is_owner:
                os.killpg(proc.pid, signal.SIGKILL)
            else:  # sudo передаст SIGTERM гостевому claude; если нет — бьём все процессы гостя
                proc.terminate()
        except (ProcessLookupError, PermissionError):
            pass
        if not self.profile.is_owner:
            asyncio.get_running_loop().call_later(5, lambda: proc.returncode is None and kill_all_processes(self.profile))

    def _schedule_idle_close(self) -> None:
        if self._idle_task:
            self._idle_task.cancel()

        async def later():
            await asyncio.sleep(settings.web_idle_seconds)
            # под _starting: иначе send(), пришедший, пока close() ждёт выхода процесса,
            # увидит его «живым», напишет в закрытый stdin и получит ложное «упал посреди ответа»
            async with self._starting:
                if self.state == "idle" and not self.pending:
                    logger.info(f"Web: closing idle CLI for {self.sid}")
                    await self.close()
        self._idle_task = asyncio.create_task(later())

    # --- разбор событий CLI ---

    def _last_text_block(self) -> Dict[str, Any]:
        if not self.blocks or self.blocks[-1]["type"] != "text":
            self.blocks.append({"type": "text", "text": "", "ts": time.time()})
        return self.blocks[-1]

    async def _handle(self, ev: Dict[str, Any]) -> None:
        t = ev.get("type")
        # подзадачи (Task) пишут свои события с parent_tool_use_id — в ленту их не тащим
        if ev.get("parent_tool_use_id"):
            return
        if t == "stream_event":
            e = ev.get("event", {})
            et = e.get("type")
            if et == "content_block_start":
                bt = e.get("content_block", {}).get("type")
                if bt == "thinking":
                    self._set_activity("Думает…")
                elif bt == "text":
                    self._set_activity("Пишет ответ…")
                    # новый текстовый блок после другого (без инструмента между ними) —
                    # тот же блок в ленте, но с новым абзацем, а не встык
                    if self.blocks and self.blocks[-1]["type"] == "text" and self.blocks[-1]["text"].strip():
                        self.blocks[-1]["text"] += "\n\n"
                        self._emit({"type": "delta", "text": "\n\n"})
            elif et == "content_block_delta" and e.get("delta", {}).get("type") == "text_delta":
                text = e["delta"].get("text", "")
                if text:
                    self._delta_seen = True
                    if self.state != "running":
                        self._set_state("running", "Пишет ответ…")
                    self._last_text_block()["text"] += text
                    self._emit({"type": "delta", "text": text})
            return

        if t == "assistant":
            if self.state != "running":  # сам начал новый ход (фоновая задача, очередь)
                self._set_state("running", "Думает…")
            for b in ev.get("message", {}).get("content", []):
                if b.get("type") == "text":
                    if not self._delta_seen and b.get("text"):
                        self._last_text_block()["text"] += b["text"]
                        self._emit({"type": "delta", "text": b["text"]})
                    self._delta_seen = False
                elif b.get("type") == "tool_use":
                    name, inp = b.get("name", ""), b.get("input", {}) or {}
                    block = {"type": "tool", "id": b.get("id"), "name": name, "ts": time.time(),
                             "summary": tool_summary(name, inp), "detail": tool_detail(name, inp)}
                    self.blocks.append(block)
                    p = None
                    if name in ("Write", "Edit", "NotebookEdit"):
                        p = inp.get("file_path") or inp.get("notebook_path")
                    elif name == "Read" and _IMAGE_RE.search(inp.get("file_path") or ""):
                        # картинку, которую Claude посмотрел (график, скриншот), показываем и
                        # человеку — как в Telegram, где прочитанные файлы тоже можно скачать
                        p = inp.get("file_path")
                    if p:
                        if p and p not in self.files:
                            self.files.append(str(Path(self.profile.workspace_dir, p)))
                    self._emit({"type": "tool", "block": block})
                    self._set_activity(_activity_for_tool(name, inp))
            return

        if t == "user":
            content = ev.get("message", {}).get("content")
            if isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        tid = b.get("tool_use_id")
                        res = _result_text(b.get("content"))
                        end = time.time()
                        for blk in self.blocks:
                            if blk.get("id") == tid:
                                blk["result"] = res
                                blk["is_error"] = bool(b.get("is_error"))
                                blk["end"] = end
                        self._emit({"type": "tool_result", "id": tid, "result": res,
                                    "is_error": bool(b.get("is_error")), "end": end})
                        self._set_activity("Думает…")
            return

        if t == "control_request":
            req = ev.get("request", {})
            if req.get("subtype") == "can_use_tool":
                asyncio.create_task(self._can_use_tool(ev.get("request_id"), req))
            return

        if t == "system":
            st = ev.get("subtype")
            if st == "init":
                session = session_manager.load_session(self.user_id, self.sid)
                if session is not None and not session.extra.get("cli_started"):
                    self._mutate(lambda s: s.extra.__setitem__("cli_started", True))
            elif st == "task_started":
                self._set_activity(f"Запустил: {ev.get('description', 'задачу')}")
            return

        if t == "rate_limit_event":
            info = ev.get("rate_limit_info", {})
            await usage.record_rate_limit(info)
            if info.get("status") not in (None, "allowed", "allowed_warning"):
                resets = info.get("resetsAt")
                when = time.strftime("%H:%M", time.localtime(resets)) if resets else "позже"
                self._emit({"type": "error", "text": f"Упёрлись в лимит подписки Claude, сброс в {when}"})
            return

        if t == "result":
            await self._on_result(ev)
            return

        if t == "prompt_suggestion":
            if self.state == "idle":  # пока генерировалась, человек уже мог написать сам
                self._set_suggestion((ev.get("suggestion") or "").strip())

    async def _collect_changed_files(self) -> None:
        """Файлы, созданные/изменённые за ход чем угодно (и скриптом через Bash) — к файлам хода."""
        before, self._snap = self._snap, None
        if before is None:
            return
        after = await asyncio.to_thread(workspace_snapshot.snapshot, self.profile.workspace_dir)
        for p in workspace_snapshot.changed(before, after):
            if str(p) not in self.files:
                self.files.append(str(p))

    async def _on_result(self, ev: Dict[str, Any]) -> None:
        usage.record_turn(self.user_id, self.profile.username, "web", ev, self.proc_prefs[0])
        await self._collect_changed_files()
        self._flush()
        stopped = self._interrupting
        self._interrupting = False
        if ev.get("is_error") and not stopped:
            text = "; ".join(ev.get("errors") or []) or (ev.get("result") or "").strip() or ev.get("subtype", "ошибка")
            if is_auth_error(text):
                await monitor.notify(f"🔐 Claude CLI разлогинился (веб, {self.profile.display}): {text[:200]}\n"
                                     "Войти заново — /login в личке с ботом.", key="auth", cooldown=3600)
                text = ("У бота слетела авторизация в Claude. "
                        + ("Нажми /login в боте." if self.profile.is_owner else "Попроси владельца бота нажать /login."))
            self._emit({"type": "error", "text": text})
        self._emit({"type": "turn_end", "stopped": stopped,
                    "duration_ms": ev.get("duration_ms"), "cost": ev.get("total_cost_usd")})
        if not stopped:
            snippet = " ".join((self._last_text or "Готово.").split())[:160]
            asyncio.create_task(push.send(self.user_id, "Claude ответил", snippet, url=f"./#{self.sid}", tag=self.sid))
        self._last_text = ""
        self._set_state("idle")
        self.last_used = time.time()
        prefs = session_manager.load_prefs(self.user_id)
        if self.proc_prefs != (prefs.get("model"), prefs.get("effort")):
            asyncio.create_task(self.close())  # следующий ход — уже с новой моделью
        else:
            self._schedule_idle_close()

    # --- разрешения и вопросы ---

    async def _respond(self, cli_id: str, response: Dict[str, Any]) -> None:
        await self._write({"type": "control_response",
                           "response": {"subtype": "success", "request_id": cli_id, "response": response}})

    async def _can_use_tool(self, cli_id: str, req: Dict[str, Any]) -> None:
        name = req.get("tool_name", "")
        inp = req.get("input", {}) or {}
        allow = {"behavior": "allow", "updatedInput": inp}
        if name == "AskUserQuestion":
            answers = await self._ask("question", {"questions": inp.get("questions", [])})
            if answers is None:
                await self._respond(cli_id, {"behavior": "deny", "message": "Пользователь не ответил на вопрос."})
            else:
                await self._respond(cli_id, {"behavior": "allow", "updatedInput": {**inp, "answers": answers}})
            return
        if name in self.approved or not self.profile.is_owner:
            await self._respond(cli_id, allow)
            return
        level = await self._ask("permission", {"tool": name, "summary": tool_summary(name, inp),
                                               "detail": tool_detail(name, inp)})
        if level in ("once", "session", "always"):
            if level != "once":
                self.approved.add(name)
                self._mutate(lambda s: s.approved_tools.add(name))
            if level == "always":
                always = session_manager.load_always_approved(self.user_id)
                always.add(name)
                session_manager.save_always_approved(self.user_id, always)
            await self._respond(cli_id, allow)
        else:
            await self._respond(cli_id, {"behavior": "deny", "message": "Пользователь отклонил это действие."})

    async def _ask(self, kind: str, payload: Dict[str, Any]):
        rid = uuid.uuid4().hex[:10]
        item = {"id": rid, "kind": kind, **payload}
        fut = asyncio.get_running_loop().create_future()
        self.pending[rid] = item
        self._waiters[rid] = fut
        self._emit({"type": "pending", "item": item})
        asyncio.create_task(push.send(
            self.user_id, "Claude ждёт ответа" if kind == "question" else "Claude просит разрешение",
            payload.get("tool") or "Вопрос в диалоге", url=f"./#{self.sid}", tag=self.sid))
        self._set_activity("Ждёт твоего ответа" if kind == "question" else "Ждёт разрешения")
        try:
            return await asyncio.wait_for(fut, PERMISSION_TIMEOUT)
        except asyncio.TimeoutError:
            return None
        finally:
            self.pending.pop(rid, None)
            self._waiters.pop(rid, None)
            self._emit({"type": "resolved", "id": rid})
            if self.state == "running":
                self._set_activity("Думает…")

    def resolve(self, rid: str, value: Any) -> bool:
        fut = self._waiters.get(rid)
        if fut is None or fut.done():
            return False
        fut.set_result(value)
        return True

    def _fail_pending(self) -> None:
        for fut in list(self._waiters.values()):
            if not fut.done():
                fut.set_result(None)

    # --- действия пользователя ---

    async def send(self, text: str, attachments: List[Dict[str, Any]]) -> Dict[str, Any]:
        if self.sid in busy.telegram_busy:
            raise Busy("Этот диалог сейчас отвечает в Telegram — дождись ответа там.")
        if self.state != "running":  # дописать в уже идущий ход можно и у края лимита
            stop_text = usage.guard(self.profile)
            if stop_text:
                raise Busy(stop_text)
        content = text.strip()
        for a in attachments:
            kind = "изображения" if a.get("is_image") else "документа"
            content += f"\n\nФайл {kind}: {a['rel']}"
        content = content.strip()
        if not content:
            raise ValueError("Пустое сообщение")
        self._set_suggestion("")

        await self._ensure_process()
        if self._idle_task:
            self._idle_task.cancel()
            self._idle_task = None
        if self.state != "running":
            self._snap = await asyncio.to_thread(workspace_snapshot.snapshot, self.profile.workspace_dir)
        if self.state == "running":
            self._flush()  # всё сказанное до вброса — отдельным куском, как и было по времени

        meta = {"source": "web", "text": text.strip(), "attachments": attachments}
        if self.state == "running":
            meta["injected"] = True

        def add(s: Session):
            if "tg_synced" not in s.extra:
                s.extra["tg_synced"] = len(s.messages)
            s.add_message("user", content, meta)
        session = self._mutate(add)
        msg = render_message(session.messages[-1])
        self._emit({"type": "user", "message": msg})

        await self._write({"type": "user", "message": {"role": "user", "content": content},
                           "parent_tool_use_id": None, "session_id": self.sid})
        if self.state != "running":
            self._set_state("running", "Думает…")
        self.last_used = time.time()
        return msg

    async def stop(self) -> None:
        if not self.alive or self.state != "running":
            return
        self._interrupting = True
        self._fail_pending()
        self._set_activity("Останавливаю…")
        await self._write({"type": "control_request", "request_id": f"int_{uuid.uuid4().hex[:8]}",
                           "request": {"subtype": "interrupt"}})
        proc = self.proc

        async def watchdog():  # не остановился за 15 с — гасим процесс целиком
            await asyncio.sleep(15)
            if self.proc is proc and self.state == "running" and self._interrupting:
                logger.warning(f"Web: interrupt ignored for {self.sid}, killing")
                self._terminate(proc)
        asyncio.create_task(watchdog())


def render_message(m: Dict[str, Any]) -> Dict[str, Any]:
    meta = m.get("metadata") or {}
    out = {"role": m.get("role"), "ts": m.get("timestamp"), "source": meta.get("source", "telegram")}
    if m.get("role") == "user" and meta.get("source") == "web":
        out["text"] = meta.get("text", m.get("content", ""))
        out["attachments"] = meta.get("attachments", [])
        out["injected"] = meta.get("injected", False)
    else:
        out["text"] = m.get("content", "")
    if meta.get("blocks"):
        out["blocks"] = meta["blocks"]
    if meta.get("files"):
        out["files"] = meta["files"]
    return out


# --- реестр ---

_convs: Dict[str, Conversation] = {}


def get(user_id: int, profile: UserProfile, sid: str) -> Optional[Conversation]:
    conv = _convs.get(sid)
    if conv is not None:
        return conv if conv.user_id == user_id else None
    if session_manager.load_session(user_id, sid) is None:
        return None
    conv = _convs[sid] = Conversation(user_id, profile, sid)
    return conv


def peek(sid: str) -> Optional[Conversation]:
    return _convs.get(sid)


async def _make_room(me: Conversation) -> None:
    live = [c for c in _convs.values() if c is not me and c.alive]
    if len(live) < settings.web_max_live:
        return
    idle = sorted((c for c in live if c.state == "idle" and not c.pending), key=lambda c: c.last_used)
    if not idle:
        raise Busy(f"Сейчас идут {len(live)} генерации — свободных мест нет, подожди немного.")
    for c in idle[:len(live) - settings.web_max_live + 1]:
        await c.close()


async def _release_for_telegram(sid: str) -> bool:
    conv = _convs.get(sid)
    if conv is None or not conv.alive:
        return True
    if conv.state == "running" or conv.pending:
        return False
    await conv.close()
    return True


busy.web_release = _release_for_telegram


def _telegram_event(sid: str, kind: str, message: Optional[Dict[str, Any]]) -> None:
    """Бот принял сообщение в этом диалоге / ответил — показать открытым вкладкам."""
    conv = _convs.get(sid)
    if conv is None:
        return
    if kind == "user":
        conv._set_suggestion("")  # ответили в Telegram — подсказка устарела
    if not conv.subscribers:
        return
    if kind == "user":
        conv._emit({"type": "user", "message": render_message(message)})
        conv._emit({"type": "tg_busy", "value": True, "started": time.time()})
        return
    if message:
        conv._emit({"type": "flushed", "message": render_message(message)})
    conv._emit({"type": "tg_busy", "value": False})
    conv._emit({"type": "turn_end", "stopped": False})


busy.web_notify = _telegram_event


async def _interrupt_guests(text: str) -> None:
    """Лимит подписки на исходе — прервать идущие ответы гостей (владельца не трогаем)."""
    for conv in list(_convs.values()):
        if not conv.profile.is_owner and conv.state == "running":
            conv._emit({"type": "error", "text": text})
            await conv.stop()


usage.interrupt_hooks.append(_interrupt_guests)


async def restart_idle(user_id: int) -> None:
    """Подключения пользователя изменились — простаивающие процессы закрыть,
    следующий ход поднимет процесс уже с новым набором MCP."""
    for c in list(_convs.values()):
        if c.user_id == user_id and c.alive and c.state == "idle" and not c.pending:
            await c.close()


async def shutdown() -> None:
    await asyncio.gather(*(c.close() for c in _convs.values() if c.alive), return_exceptions=True)

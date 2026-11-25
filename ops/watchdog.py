#!/usr/bin/python3 -I
"""Сторож сервера: шлёт в чат мониторинга, если что-то легло.

Отдельно от бота (systemd timer sj-watchdog, раз в 3 минуты, от admin) — чтобы
сообщить и о том, что упал сам бот. Только stdlib. Токен бота — из .env,
id чата — из data/monitoring.json (его записывает /monitor_here в боте).

Пишет при появлении проблемы и при её исчезновении; пока висит — раз в 2 часа.
"""

import json
import os
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path

BOT_DIR = Path(__file__).resolve().parent.parent
STATE = BOT_DIR / "data" / "watchdog-state.json"
MONITOR = BOT_DIR / "data" / "monitoring.json"

KEY_UNITS = ["nginx", "simplejack", "claude-telegram-bot", "puto-autonomo", "mariadb"]
URLS = {
    "сайт simplejack": "https://a-maksimov.me/simplejack/",
    "Claude Web": "https://a-maksimov.me/simplejack/apps/claude/api/config",
}
REMIND_EVERY = 2 * 3600
DISK_LIMIT = 0.90
MEM_MIN_MB = 150


def env_token() -> str:
    for line in (BOT_DIR / ".env").read_text().splitlines():
        if line.startswith("TELEGRAM_BOT_TOKEN="):
            return line.split("=", 1)[1].strip().strip("'\"")
    raise SystemExit("no TELEGRAM_BOT_TOKEN")


def send(token: str, chat_id: int, text: str) -> None:
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}).encode()
    urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=20).read()


def sh(*cmd) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout.strip()


def check() -> dict:
    problems = {}
    for unit in KEY_UNITS:
        state = sh("systemctl", "is-active", unit)
        if state != "active":
            problems[f"unit:{unit}"] = f"🔴 {unit}: {state or 'unknown'}"
    for line in sh("systemctl", "--failed", "--no-legend", "--plain", "--no-pager").splitlines():
        unit = line.split()[0] if line.split() else ""
        name = unit.removesuffix(".service")
        if unit and name not in KEY_UNITS:
            problems[f"failed:{unit}"] = f"🔴 упал юнит {unit}"
    for name, url in URLS.items():
        try:
            code = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "sj-watchdog"}),
                                          timeout=20).status
        except urllib.error.HTTPError as e:
            code = e.code
        except Exception as e:
            code = type(e).__name__
        if code != 200:
            problems[f"url:{url}"] = f"🔴 {name} не отвечает ({code}): {url}"
    du = shutil.disk_usage("/")
    if du.used / du.total > DISK_LIMIT:
        problems["disk"] = f"🟠 диск заполнен на {du.used / du.total:.0%} (свободно {du.free // 2**30} ГБ)"
    mem = {l.split(":")[0]: int(l.split()[1]) for l in open("/proc/meminfo") if ":" in l}
    if mem.get("MemAvailable", 10**9) // 1024 < MEM_MIN_MB:
        problems["mem"] = f"🟠 свободной памяти {mem['MemAvailable'] // 1024} МБ"
    return problems


def main() -> None:
    try:
        chat_id = json.loads(MONITOR.read_text())["chat_id"]
    except Exception:
        return  # чат мониторинга ещё не назначен
    token = env_token()
    try:
        state = json.loads(STATE.read_text())
    except Exception:
        state = {}
    now = time.time()
    msgs = []

    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    if state.get("boot_id") and state["boot_id"] != boot_id:
        up = float(Path("/proc/uptime").read_text().split()[0])
        msgs.append(f"🔄 Сервер перезагружался ({int(up // 60)} мин назад), ядро {os.uname().release}")
    state["boot_id"] = boot_id

    problems = check()
    old = state.get("problems", {})
    new = {k: v for k, v in problems.items() if k not in old}
    gone = {k: v for k, v in old.items() if k not in problems}
    if new:
        msgs.append("\n".join(new.values()))
    if gone:
        msgs.append("✅ Починилось:\n" + "\n".join(v.split(" ", 1)[1] for v in gone.values()))
    if problems and not new and now - state.get("reminded", 0) > REMIND_EVERY:
        msgs.append("⏰ Всё ещё не работает:\n" + "\n".join(problems.values()))
        state["reminded"] = now
    if new:
        state["reminded"] = now
    state["problems"] = problems

    for m in msgs:
        try:
            send(token, chat_id, m)
        except Exception as e:
            print("send failed:", e)
            return  # не сохраняем состояние — попробуем в следующий раз
    STATE.write_text(json.dumps(state, ensure_ascii=False))


if __name__ == "__main__":
    main()

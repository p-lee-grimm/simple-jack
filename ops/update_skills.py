#!/usr/bin/python3 -I
"""Обновить общие навыки Claude в /opt/claude-skills (git pull) и сообщить в мониторинг.

systemd sj-skills-update.timer, раз в неделю, от root (папка принадлежит root,
чтобы Claude гостей не мог её менять). Только stdlib. Новая версия — сообщение
в чат мониторинга со списком изменений; ошибка обновления — тоже.
"""

import json
import re
import subprocess
import urllib.parse
import urllib.request
from pathlib import Path

SKILLS = Path("/opt/claude-skills")
BOT_DIR = Path(__file__).resolve().parent.parent


def git(repo: Path, *args) -> str:
    return subprocess.run(["git", "-c", f"safe.directory={repo}", "-C", str(repo), *args],
                          capture_output=True, text=True, timeout=120, check=True).stdout.strip()


def version(repo: Path) -> str:
    m = re.search(r'^\s*version:\s*"?([^"\n]+)"?', (repo / "SKILL.md").read_text(encoding="utf-8"), re.M)
    return m.group(1) if m else "?"


def notify(text: str) -> None:
    try:
        chat = json.loads((BOT_DIR / "data" / "monitoring.json").read_text())["chat_id"]
        token = next(l.split("=", 1)[1].strip().strip("'\"") for l in (BOT_DIR / ".env").read_text().splitlines()
                     if l.startswith("TELEGRAM_BOT_TOKEN="))
    except Exception as e:
        print("no monitoring:", e)
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text[:4000], "disable_web_page_preview": "true"}).encode()
    urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=20).read()


def main() -> None:
    for repo in sorted(p for p in SKILLS.iterdir() if (p / ".git").is_dir()):
        try:
            before, old_ver = git(repo, "rev-parse", "HEAD"), version(repo)
            git(repo, "pull", "--ff-only", "-q")
            after = git(repo, "rev-parse", "HEAD")
            subprocess.run(["chmod", "-R", "a+rX,go-w", str(repo)], check=True)
            if after != before:
                log = git(repo, "log", "--format=• %s", f"{before}..{after}").splitlines()
                more = f"\n… и ещё {len(log) - 8}" if len(log) > 8 else ""
                notify(f"🧩 Навык {repo.name} обновлён: {old_ver} → {version(repo)}\n" + "\n".join(log[:8]) + more)
            print(repo.name, "updated" if after != before else "up to date")
        except Exception as e:
            print(repo.name, "failed:", e)
            notify(f"⚠️ Не удалось обновить навык {repo.name}: {e}")


if __name__ == "__main__":
    main()

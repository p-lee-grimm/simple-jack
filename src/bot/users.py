"""Who may talk to the bot, and where each user's Claude runs.

The owner (ALLOWED_USERNAME) runs Claude as the bot's own unix user, in
WORKSPACE_DIR, with per-tool approval buttons.

Guests (GUEST_USERS) run Claude as a separate unprivileged unix user via
`sudo -u`, with every tool allowed. The OS keeps them inside their folder:
the guest unix user has no access to /home/admin (ACL `u:<guest>:---`), so
even Bash can't read the owner's files. The bot itself still runs as admin,
so anything it does inside a guest folder on the guest's behalf (copying an
uploaded file in, sending a file out) goes through `sudo -u <guest>` too —
otherwise a symlink planted in the folder would make the bot read or
overwrite the owner's files.
"""

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional

from config.settings import settings


@dataclass(frozen=True)
class UserProfile:
    # Ключ пользователя: Telegram-ник, а у кого ника нет — "id:<числовой id>"
    username: str
    workspace_dir: Path
    run_as: Optional[str] = None  # unix user for guests; None = the bot's own user
    label: Optional[str] = None   # как показывать человека (имя), если ника нет

    @property
    def display(self) -> str:
        if self.username.startswith("id:"):
            return self.label or self.username
        return "@" + self.username

    @property
    def is_owner(self) -> bool:
        return self.run_as is None

    @property
    def cli_path(self) -> str:
        return settings.claude_cli_path if self.is_owner else settings.guest_claude_cli_path

    def contains(self, path: Path) -> bool:
        """True if the path, symlinks resolved, lies inside this user's workspace."""
        try:
            return path.resolve().is_relative_to(self.workspace_dir.resolve())
        except (OSError, RuntimeError):
            return False


def _parse_guests(raw: str) -> Dict[str, UserProfile]:
    """GUEST_USERS=tg_username:unix_user:/abs/workspace[,more...]"""
    guests = {}
    for item in filter(None, (s.strip() for s in raw.split(","))):
        username, unix_user, workspace = item.split(":", 2)
        guests[username.lstrip("@")] = UserProfile(
            username=username.lstrip("@"),
            workspace_dir=Path(workspace),
            run_as=unix_user,
        )
    return guests


_OWNER = UserProfile(settings.allowed_username, Path(settings.workspace_dir))
_GUESTS = _parse_guests(settings.guest_users)

# Гости, одобренные кнопкой в чате мониторинга (src/ops/access.py), — в
# data/guests.json, чтобы не трогать .env и не перезапускать бота.
_GUESTS_FILE = Path(settings.data_dir) / "guests.json"
# Гости по числовому id Telegram (из guests.json и GUEST_USER_IDS). Кто здесь есть,
# пускается только по id: ник можно сменить, освободившийся займёт чужой человек
_BY_ID: Dict[int, UserProfile] = {}


def _load_env_guest_ids() -> None:
    for item in filter(None, (s.strip() for s in settings.guest_user_ids.split(","))):
        username, user_id = item.rsplit(":", 1)
        profile = _GUESTS.get(username.lstrip("@"))
        if profile is not None:
            _BY_ID[int(user_id)] = profile


_load_env_guest_ids()


def _load_dynamic_guests() -> None:
    import json
    try:
        data = json.loads(_GUESTS_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    for username, g in data.items():
        profile = _GUESTS.setdefault(username, UserProfile(username, Path(g["workspace"]), run_as=g["unix_user"],
                                                           label=g.get("name")))
        if g.get("user_id"):
            _BY_ID[int(g["user_id"])] = profile


def add_guest(username: str, unix_user: str, workspace: Path, user_id: int,
              name: Optional[str] = None) -> UserProfile:
    import json
    import time
    try:
        data = json.loads(_GUESTS_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    data[username] = {"unix_user": unix_user, "workspace": str(workspace), "user_id": user_id,
                      "name": name, "added": time.strftime("%Y-%m-%d %H:%M:%S")}
    _GUESTS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    profile = _GUESTS[username] = UserProfile(username, workspace, run_as=unix_user, label=name)
    _BY_ID[user_id] = profile
    return profile


def guest_unix_users() -> set:
    return {p.run_as for p in _GUESTS.values()}


_load_dynamic_guests()


def get_profile(username: Optional[str], user_id: Optional[int] = None) -> Optional[UserProfile]:
    """По числовому id Telegram. Ник — только запасной путь для гостя, чей id не
    записан: владельца и гостей с известным id по нику не пускаем никогда."""
    if user_id is not None:
        uid = int(user_id)
        if uid == settings.allowed_user_id:
            return _OWNER
        profile = _BY_ID.get(uid) or _GUESTS.get(f"id:{uid}")
        if profile is not None:
            return profile
    if username and username in _GUESTS:
        profile = _GUESTS[username]
        if not any(p is profile for p in _BY_ID.values()):
            return profile
    return None


def profile_of(user) -> Optional[UserProfile]:
    """Профиль по telegram.User (или чему угодно с .username и .id)."""
    return get_profile(getattr(user, "username", None), getattr(user, "id", None)) if user else None


def is_allowed(username: Optional[str], user_id: Optional[int] = None) -> bool:
    return get_profile(username, user_id) is not None


def is_owner(user_id: Optional[int]) -> bool:
    return user_id is not None and int(user_id) == settings.allowed_user_id


def all_usernames() -> list:
    return [_OWNER.username, *_GUESTS]


def _sudo(run_as: str, *argv: str) -> list:
    return ["sudo", "-n", "-u", run_as, "--", *argv]


def write_file_as(profile: UserProfile, src: Path, dest: Path) -> None:
    """Copy src (bot-readable) to dest as the profile's unix user."""
    if profile.is_owner:
        import shutil
        shutil.copyfile(src, dest)
        return
    with open(src, "rb") as f:
        subprocess.run(
            _sudo(profile.run_as, "sh", "-c", 'cat > "$1"', "_", str(dest)),
            stdin=f, check=True, capture_output=True, timeout=60,
        )


def read_file_as(profile: UserProfile, path: Path) -> bytes:
    """Read a file with the profile's own permissions."""
    if profile.is_owner:
        return path.read_bytes()
    result = subprocess.run(
        _sudo(profile.run_as, "cat", "--", str(path)),
        check=True, capture_output=True, timeout=60,
    )
    return result.stdout


def delete_file_as(profile: UserProfile, path: Path) -> None:
    """Delete one regular file with the profile's own permissions (a guest can't touch ours)."""
    if profile.is_owner:
        path.unlink()
        return
    subprocess.run(_sudo(profile.run_as, "rm", "-f", "--", str(path)),
                   check=True, capture_output=True, timeout=30)


GUEST_TOKEN_DIR = ".config/claude-bot"


def sync_guest_tokens(profiles=None) -> None:
    """Положить токен подписки (CLAUDE_CODE_OAUTH_TOKEN бота) каждому гостю в файл.

    Раньше токен шёл через `sudo --preserve-env`, и sudo записывал его значение
    в журнал. Теперь его читает лаунчер settings.guest_launcher из
    ~/.config/claude-bot/oauth-token гостя (600, владелец — гость). Пишем через
    stdin, чтобы значение не попало ни в аргументы, ни в лог sudo.
    Гость и раньше мог прочитать токен из окружения своего процесса — новой
    утечки к нему нет.
    """
    import logging
    import os
    log = logging.getLogger(__name__)
    token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
    if not token:
        return
    for profile in (profiles if profiles is not None else list(_GUESTS.values())):
        script = ('umask 077; t=$(cat); mkdir -p "$HOME/{d}" && f="$HOME/{d}/oauth-token" && '
                  '{{ [ "$(cat "$f" 2>/dev/null)" = "$t" ] || printf %s "$t" > "$f"; }}'
                  ).format(d=GUEST_TOKEN_DIR)
        try:
            subprocess.run(["sudo", "-n", "-u", profile.run_as, "-H", "--", "sh", "-c", script],
                           input=token.encode(), check=True, capture_output=True, timeout=20)
        except Exception as e:
            log.error(f"Failed to sync Claude token for guest {profile.run_as}: {e}")


def kill_all_processes(profile: UserProfile) -> None:
    """Kill every process of a guest unix user (the bot can't signal them directly)."""
    if profile.is_owner:
        return
    subprocess.run(["sudo", "-n", "pkill", "-KILL", "-u", profile.run_as],
                   capture_output=True, timeout=10)

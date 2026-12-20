"""Configuration settings loaded from .env file."""

from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings."""

    telegram_bot_token: str
    allowed_username: str
    # Владелец опознаётся только по числовому id: ник можно сменить или
    # освободить, и его займёт кто-то другой
    allowed_user_id: int
    claude_cli_path: str
    workspace_dir: str
    data_dir: str
    session_timeout_hours: int = 24

    # Гости: "tg_username:unix_user:/abs/workspace", через запятую.
    # Claude у гостя запускается через sudo -u unix_user со всеми инструментами;
    # за пределы папки его не пускают права ОС (см. src/bot/users.py).
    guest_users: str = ""
    # Числовые id гостей из GUEST_USERS: "tg_username:id", через запятую.
    # Гость с известным id пускается только по нему; ник — запасной путь для тех, чей id не указан
    guest_user_ids: str = ""
    # Копия CLI вне /home/admin — гостевой unix-пользователь туда не дотягивается
    guest_claude_cli_path: str = "/opt/claude/claude"
    # Root-овый скрипт рядом с CLI: берёт токен из ~/.config/claude-bot/oauth-token
    # гостя и запускает guest_claude_cli_path (см. users.sync_guest_tokens)
    guest_launcher: str = "/opt/claude/guest-claude"

    # Локальный Bot API сервер: облачный api.telegram.org не отдаёт боту файлы
    # больше 20 МБ, локальный снимает этот потолок.
    telegram_api_base_url: str = "https://api.telegram.org/bot"
    telegram_api_base_file_url: str = "https://api.telegram.org/file/bot"
    telegram_local_mode: bool = False
    max_download_mb: int = 20
    max_upload_mb: int = 50

    # Веб-интерфейс (src/web): слушает только localhost, наружу — через nginx,
    # который срезает префикс web_public_url. Вход — одноразовым кодом из /otp.
    web_enabled: bool = True
    web_host: str = "127.0.0.1"
    web_port: int = 8770
    web_public_url: str = "https://a-maksimov.me/simplejack/apps/claude/"
    # Сколько живых процессов Claude держит веб на всех (каждый ~250 МБ RAM)
    web_max_live: int = 2
    # Через сколько секунд простоя закрывать процесс после ответа
    web_idle_seconds: int = 180

    # Google OAuth-клиент для подключения Drive/Docs/Sheets (src/connect);
    # пусто — Google в «Подключениях» не показывается
    # Groq: распознавание голосовых (src/media/transcribe.py); пусто — голосовые не принимаем
    groq_api_key: str = ""

    google_client_id: str = ""
    google_client_secret: str = ""

    model_config = SettingsConfigDict(
        env_file='.env',
        env_file_encoding='utf-8',
        extra='ignore',  # e.g. CLAUDE_CODE_OAUTH_TOKEN is for the CLI, not for us
        case_sensitive=False
    )

    @property
    def sessions_dir(self) -> Path:
        """Path to sessions directory."""
        return Path(self.data_dir) / "sessions"

    @property
    def media_dir(self) -> Path:
        """Path to media directory."""
        return Path(self.data_dir) / "media"

    @property
    def logs_dir(self) -> Path:
        """Path to logs directory."""
        return Path(self.data_dir) / "logs"


    @property
    def max_download_bytes(self) -> int:
        """Предел размера входящего файла в байтах."""
        return self.max_download_mb * 1024 * 1024

    @property
    def max_upload_bytes(self) -> int:
        """Предел размера исходящего файла в байтах."""
        return self.max_upload_mb * 1024 * 1024


# Global settings instance
settings = Settings()

"""Re-authorization of the Claude CLI through Telegram.

`claude auth login` prints an OAuth URL and waits for the code from the
callback page. We run it inside a pseudo-terminal, hand the URL to the user,
and feed the code they send back into the prompt.
"""

import asyncio
import json
import os
import pty
import re
import select
import subprocess
import time
from typing import Optional

from config.settings import settings
from src.utils.logger import setup_logger


logger = setup_logger(__name__)

# Substrings of CLI errors that mean the stored credentials are unusable
_AUTH_ERROR_MARKERS = (
    "failed to authenticate",
    "oauth session expired",
    "oauth token has expired",
    "authentication_error",
    "invalid api key",
    "not logged in",
    "please run /login",
)

_ANSI_RE = re.compile(r"\x1b\][^\x07]*\x07|\x1b\[[0-9;?]*[A-Za-z]")
_URL_RE = re.compile(r"https://\S+/oauth/authorize\?\S+")

URL_TIMEOUT = 30.0     # seconds to wait for the CLI to print the URL
CODE_TIMEOUT = 60.0    # seconds to wait for the CLI after the code is pasted
FLOW_TTL = 15 * 60     # abandon a login nobody finished


def is_auth_error(error: Optional[str]) -> bool:
    if not error:
        return False
    low = error.lower()
    return any(marker in low for marker in _AUTH_ERROR_MARKERS)


class LoginFlow:
    """A single in-progress `claude auth login` session."""

    def __init__(self):
        self._proc: Optional[subprocess.Popen] = None
        self._master_fd: Optional[int] = None
        self._started_at = 0.0
        self._lock = asyncio.Lock()
        self.url: Optional[str] = None

    @property
    def awaiting_code(self) -> bool:
        if self._proc is None:
            return False
        if self._proc.poll() is not None or time.monotonic() - self._started_at > FLOW_TTL:
            self._cleanup()
            return False
        return True

    async def start(self) -> str:
        """Start a login (or reuse the pending one) and return the OAuth URL."""
        async with self._lock:
            if self.awaiting_code and self.url:
                return self.url
            self._cleanup()
            return await asyncio.to_thread(self._spawn)

    async def submit(self, code: str) -> tuple[bool, str]:
        """Feed the code into the CLI. Returns (success, message)."""
        async with self._lock:
            if not self.awaiting_code:
                return False, "Нет активного входа — запустите /login."
            try:
                output, rc = await asyncio.to_thread(self._send_code, code.strip())
            finally:
                self._cleanup()
            status = await auth_status()
            if status.get("loggedIn") and rc == 0:
                return True, status.get("email") or ""
            tail = output.strip().splitlines()[-3:] if output.strip() else []
            return False, "\n".join(tail) or f"claude auth login завершился с кодом {rc}"

    def cancel(self):
        self._cleanup()

    # --- blocking helpers (run in a thread) ---

    def _spawn(self) -> str:
        master, slave = pty.openpty()
        env = dict(os.environ, BROWSER="true")  # no browser on the server
        self._proc = subprocess.Popen(
            [settings.claude_cli_path, "auth", "login"],
            stdin=slave, stdout=slave, stderr=slave,
            env=env, start_new_session=True, close_fds=True,
        )
        os.close(slave)
        self._master_fd = master
        self._started_at = time.monotonic()

        buf = ""
        deadline = time.monotonic() + URL_TIMEOUT
        while time.monotonic() < deadline:
            buf += self._read(timeout=1.0)
            clean = _ANSI_RE.sub("", buf)
            match = _URL_RE.search(clean)
            if match and "paste code" in clean.lower():
                self.url = match.group(0)
                logger.info("Claude login flow started, waiting for code")
                return self.url
            if self._proc.poll() is not None:
                break
        self._cleanup()
        raise RuntimeError(f"claude auth login не выдал ссылку: {_ANSI_RE.sub('', buf)[-300:]}")

    def _send_code(self, code: str) -> tuple[str, int]:
        os.write(self._master_fd, code.encode() + b"\r")
        buf = ""
        deadline = time.monotonic() + CODE_TIMEOUT
        while time.monotonic() < deadline and self._proc.poll() is None:
            buf += self._read(timeout=1.0)
        buf += self._read(timeout=0.2)
        rc = self._proc.poll()
        clean = _ANSI_RE.sub("", buf)
        logger.info(f"Claude login finished: rc={rc}, output={clean.strip()[-200:]!r}")
        return clean, -1 if rc is None else rc

    def _read(self, timeout: float) -> str:
        if self._master_fd is None:
            return ""
        ready, _, _ = select.select([self._master_fd], [], [], timeout)
        if not ready:
            return ""
        try:
            return os.read(self._master_fd, 65536).decode(errors="replace")
        except OSError:  # EIO once the child closes the pty
            return ""

    def _cleanup(self):
        if self._proc is not None and self._proc.poll() is None:
            self._proc.kill()
            self._proc.wait()
        self._proc = None
        if self._master_fd is not None:
            try:
                os.close(self._master_fd)
            except OSError:
                pass
        self._master_fd = None
        self.url = None


async def auth_status() -> dict:
    proc = await asyncio.create_subprocess_exec(
        settings.claude_cli_path, "auth", "status",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, _ = await proc.communicate()
    try:
        return json.loads(out)
    except ValueError:
        return {}


login_flow = LoginFlow()

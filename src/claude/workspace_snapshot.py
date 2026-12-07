"""Что ход Claude создал или изменил в рабочей папке.

Перед ходом снимаем (путь → mtime, размер), после — сравниваем. Так видны файлы,
сделанные чем угодно: Write/Edit, python-скриптом через Bash, конвертером.
Раньше сравнивались только множества имён, и перезаписанный скриптом .docx
не попадал в «созданные файлы» — человеку приходилось просить его отдельно.

Обход — lstat без перехода по симлинкам: снимок делает admin, в т.ч. в папках
гостей (у admin там ACL на чтение каталогов); сами файлы гостю отдаются потом
только его правами (users.read_file_as).
"""

import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".claude", ".cache",
             ".config", ".local", ".npm", ".ipython", ".mypy_cache", ".pytest_cache"}
# служебное и «живые» файлы, которые меняются сами по себе (базы, логи, блокировки)
_NOISE_RE = re.compile(
    r"(\.(db|sqlite3?|db-journal|log|tmp|pyc|swp|swo|lock|pid|sock|part|crdownload)$"
    r"|-(wal|shm|journal)$|^~\$|^\.~lock\.|^\.DS_Store$)", re.I)
_SKIP_NAMES = {"CLAUDE.md", "memory.md"}  # память гостя — не артефакт
MAX_ENTRIES = 50_000  # больше — не снимаем вовсе (папка не для этого)

Snapshot = Dict[str, Tuple[int, int]]


def snapshot(root: Path) -> Optional[Snapshot]:
    """{абсолютный путь: (mtime_ns, size)} обычных файлов; None — папки нет или она огромна."""
    if not root.is_dir():
        return None
    out: Snapshot = {}
    stack = [str(root)]
    while stack:
        d = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False):
                        if e.name not in SKIP_DIRS and not e.name.startswith("."):
                            stack.append(e.path)
                    elif e.is_file(follow_symlinks=False):
                        st = e.stat(follow_symlinks=False)
                        out[e.path] = (st.st_mtime_ns, st.st_size)
                        if len(out) > MAX_ENTRIES:
                            return None
                except OSError:
                    continue
    return out


def changed(before: Optional[Snapshot], after: Optional[Snapshot], limit: int = 50) -> List[Path]:
    """Новые и изменённые файлы, свежие первыми; шум (базы, логи, временные) отброшен."""
    if before is None or after is None:
        return []
    out = []
    for path, (mtime, size) in after.items():
        old = before.get(path)
        if old is not None and old == (mtime, size):
            continue
        name = os.path.basename(path)
        if name in _SKIP_NAMES or _NOISE_RE.search(name) or size == 0:
            continue
        out.append((mtime, path))
    out.sort(reverse=True)
    return [Path(p) for _, p in out[:limit]]

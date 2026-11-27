#!/bin/sh
# Подключить общие навыки Claude из /opt/claude-skills пользователю: ссылки в
# ~/.claude/skills/. Сами навыки принадлежат root и только читаются — Claude
# гостя не может их испортить или «обновить»; обновляет ops/update_skills.py.
# Запуск: sudo sh ops/link-skills.sh <unix_user>   (вызывает и ops/add-guest.sh)
set -eu
u="$1"
home=$(getent passwd "$u" | cut -d: -f6)
[ -n "$home" ] || { echo "no such user: $u" >&2; exit 2; }
sudo -u "$u" mkdir -p "$home/.claude/skills"
for d in /opt/claude-skills/*/; do
    [ -f "$d/SKILL.md" ] || continue
    name=$(basename "$d")
    sudo -u "$u" ln -sfn "${d%/}" "$home/.claude/skills/$name"
    echo "linked $name for $u"
done

#!/bin/sh
# Завести гостя бота (рецепт из README, раздел «Гости»): unix-пользователь,
# личная папка, ACL — бот (admin) видит его папку, он /home/admin — нет.
# Запускает бот через `sudo -n sh ops/add-guest.sh <unix_user>` при одобрении
# заявки в чате мониторинга (src/ops/access.py). Повторный запуск безопасен.
set -eu
u="$1"
echo "$u" | grep -Eq '^g_[a-z0-9_]{1,28}$' || { echo "bad user name: $u" >&2; exit 2; }
BOT_DIR=$(dirname "$(dirname "$(readlink -f "$0")")")
home="/home/$u"

id "$u" >/dev/null 2>&1 || useradd -m -d "$home" -s /usr/sbin/nologin "$u"
chmod 700 "$home"
sudo -u "$u" mkdir -p "$home/workspace"
setfacl -R -m "u:admin:rwX,d:u:admin:rwX,d:u:$u:rwX" "$home"
setfacl -m "u:$u:---" /home/admin
[ -e "$home/workspace/CLAUDE.md" ] || sudo -u "$u" tee "$home/workspace/CLAUDE.md" < "$BOT_DIR/config/guest-CLAUDE.md" >/dev/null
[ -e "$home/workspace/memory.md" ] || printf '# Память\n\n_Пока пусто._\n' | sudo -u "$u" tee "$home/workspace/memory.md" >/dev/null
sh "$BOT_DIR/ops/link-skills.sh" "$u" >/dev/null
echo "ok $home/workspace"

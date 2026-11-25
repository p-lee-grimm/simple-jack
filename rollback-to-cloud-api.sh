#!/usr/bin/env bash
# Возврат бота на облачный Bot API (лимит файлов снова 20 МБ).
set -euo pipefail
cd "$(dirname "$0")"
TOKEN=$(grep -E '^TELEGRAM_BOT_TOKEN=' .env | cut -d= -f2- | tr -d '"'"'"' \r')
echo "Разлогиниваю с локального сервера..."
curl -s -m 20 "http://127.0.0.1:8081/bot${TOKEN}/logOut"; echo
sed -i '/^TELEGRAM_LOCAL_MODE=/d;/^TELEGRAM_API_BASE_URL=/d;/^TELEGRAM_API_BASE_FILE_URL=/d;/^MAX_DOWNLOAD_MB=/d' .env
sudo systemctl restart claude-telegram-bot
sleep 5
systemctl is-active claude-telegram-bot
echo "Бот снова на api.telegram.org"

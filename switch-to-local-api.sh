#!/usr/bin/env bash
# Переводит бота с облачного Bot API на локальный сервер (файлы до 50 МБ).
# Внимание: рвёт текущую сессию бота — запускать из ssh, не из чата с ботом.
set -euo pipefail
cd "$(dirname "$0")"

TOKEN=$(grep -E '^TELEGRAM_BOT_TOKEN=' .env | cut -d= -f2- | tr -d '"'"'"' \r')
[ -n "$TOKEN" ] || { echo "Не нашёл TELEGRAM_BOT_TOKEN в .env"; exit 1; }

echo "1/4 Проверяю локальный сервер..."
curl -sf -m 5 http://127.0.0.1:8081/bot000:invalid/getMe >/dev/null 2>&1 || true
sudo docker ps --filter name=telegram-bot-api --format '{{.Status}}' | grep -q Up \
  || { echo "Контейнер telegram-bot-api не запущен"; exit 1; }

echo "2/4 Разлогиниваю бота из облака..."
OUT=$(curl -s -m 20 "https://api.telegram.org/bot${TOKEN}/logOut" || true)
echo "    $OUT"
echo "$OUT" | grep -q '"ok":true' || echo "    (если бот уже разлогинен — это нормально)"
sleep 3

echo "3/4 Прописываю локальный режим в .env..."
sed -i '/^TELEGRAM_LOCAL_MODE=/d;/^TELEGRAM_API_BASE_URL=/d;/^TELEGRAM_API_BASE_FILE_URL=/d;/^MAX_DOWNLOAD_MB=/d' .env
cat >> .env <<'ENV'
TELEGRAM_LOCAL_MODE=true
TELEGRAM_API_BASE_URL=http://127.0.0.1:8081/bot
TELEGRAM_API_BASE_FILE_URL=http://127.0.0.1:8081/file/bot
MAX_DOWNLOAD_MB=50
ENV

echo "4/4 Перезапускаю бота..."
sudo systemctl restart claude-telegram-bot
sleep 6
systemctl is-active claude-telegram-bot
curl -s -m 10 "http://127.0.0.1:8081/bot${TOKEN}/getMe" | head -c 200; echo
echo "Готово. Пришли боту файл больше 20 МБ для проверки."

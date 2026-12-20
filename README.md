# Claude Telegram Bot

Telegram bot for integration with Claude Code CLI.

## Features

- Process text messages via Claude Code
- Support for images and documents
- Conversation context persistence
- Automatic sending of created files
- Long response splitting
- Username filtering

## Project Structure

```
claude-telegram-bot/
├── .env                  # Configuration
├── requirements.txt      # Python dependencies
├── config/
│   └── settings.py      # Application settings
├── src/
│   ├── main.py          # Entry point
│   ├── bot/             # Telegram handlers
│   ├── claude/          # Claude CLI integration
│   ├── media/           # Media file handling
│   └── utils/           # Utilities
├── data/
│   ├── sessions/        # Conversation history
│   ├── media/           # Temporary media files
│   └── logs/            # Logs
└── workspace/           # Working directory for Claude
```

## Installation and Setup

### 1. Prerequisites

- Python 3.13+
- [Claude Code CLI](https://claude.ai/code) — installed and authenticated (`claude --version`)
- Telegram Bot Token — obtain from [@BotFather](https://t.me/BotFather)

### 2. Clone the Repository

```bash
git clone https://github.com/p-lee-grimm/simple-jack.git claude-telegram-bot
cd claude-telegram-bot
```

### 3. Virtual Environment and Dependencies

```bash
python3 -m venv ~/envs/claude-bot-env
source ~/envs/claude-bot-env/bin/activate
pip install -r requirements.txt
```

### 4. Configuration

Create a `.env` file in the project root:

```bash
cp .env.example .env
nano .env
```

Contents of `.env`:

```env
TELEGRAM_BOT_TOKEN=your_bot_token_here
ALLOWED_USERNAME=your_telegram_username
ALLOWED_USER_ID=123456789
CLAUDE_CLI_PATH=/home/YOUR_USERNAME/.local/bin/claude
WORKSPACE_DIR=/home/YOUR_USERNAME/claude-telegram-bot/workspace
DATA_DIR=/home/YOUR_USERNAME/claude-telegram-bot/data
SESSION_TIMEOUT_HOURS=24
```

Set file permissions:

```bash
chmod 600 .env
```

### 5. Running

**Manually (for development and debugging):**

```bash
source ~/envs/claude-bot-env/bin/activate
python -m src.main
```

**As a systemd service (for production):**

Edit `claude-telegram-bot.service`, replacing `YOUR_USERNAME` with your username, then install the service:

```bash
sudo cp claude-telegram-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable claude-telegram-bot
sudo systemctl start claude-telegram-bot
```

## Bot Commands

- `/start` - greeting and instructions
- `/help` - usage help
- `/reset` - clear conversation history

## Service Management

```bash
# Check status
sudo systemctl status claude-telegram-bot.service

# Stop
sudo systemctl stop claude-telegram-bot.service

# Start
sudo systemctl start claude-telegram-bot.service

# Restart
sudo systemctl restart claude-telegram-bot.service

# Disable autostart
sudo systemctl disable claude-telegram-bot.service

# Enable autostart
sudo systemctl enable claude-telegram-bot.service
```

## Viewing Logs

```bash
# systemd logs
journalctl -u claude-telegram-bot.service -f

# File logs
tail -f ~/claude-telegram-bot/data/logs/bot.log
```

## Configuration

The `.env` file contains:
- `TELEGRAM_BOT_TOKEN` - Telegram bot token
- `ALLOWED_USERNAME` - owner's username (display and session key only)
- `ALLOWED_USER_ID` - owner's numeric Telegram id; the owner is recognised by it alone
- `CLAUDE_CLI_PATH` - path to Claude CLI
- `WORKSPACE_DIR` - working directory
- `DATA_DIR` - data directory
- `SESSION_TIMEOUT_HOURS` - session timeout

## Technologies

- Python 3.13
- python-telegram-bot 21.0
- pydantic 2.12+
- aiofiles
- Claude Code CLI

## Security

- Username filtering at the MessageFilter level
- Bot token stored in .env with 600 permissions
- Isolated workspaces per user
- Logging of all actions

## Файлы больше 20 МБ

Облачный `api.telegram.org` не отдаёт боту файлы больше 20 МБ — `getFile` отвечает
`File is too big`. Чтобы принимать до 50 МБ, нужен локальный Bot API сервер.

1. Получи `api_id` и `api_hash` на https://my.telegram.org → API development tools.
2. Подними сервер:
   ```
   TELEGRAM_API_ID=... TELEGRAM_API_HASH=... \
     docker compose -f docker-compose.botapi.yml up -d
   ```
3. Разлогинь бота из облака (иначе локальный сервер его не примет):
   ```
   curl -s "https://api.telegram.org/bot<ТОКЕН>/logOut"
   ```
4. Допиши в `.env`:
   ```
   TELEGRAM_LOCAL_MODE=true
   TELEGRAM_API_BASE_URL=http://127.0.0.1:8081/bot
   TELEGRAM_API_BASE_FILE_URL=http://127.0.0.1:8081/file/bot
   MAX_DOWNLOAD_MB=50
   ```
5. `sudo systemctl restart claude-telegram-bot`

Вернуться в облако: убрать эти строки из `.env`, вызвать `logOut` уже на локальном
сервере (`curl "http://127.0.0.1:8081/bot<ТОКЕН>/logOut"`) и перезапустить бота.

## Гости

`GUEST_USERS=tg_username:unix_user:/home/unix_user/workspace` в `.env` пускает в бота
ещё людей. Их числовые id — в `GUEST_USER_IDS=tg_username:id,...`: гость с известным id
пускается только по нему, а не по нику (освободившийся ник может занять чужой). У гостя Claude запускается через `sudo -u unix_user` со всеми инструментами
(`--dangerously-skip-permissions`), а за пределы папки его не пускают права ОС:

```
sudo useradd -m -d /home/ulya -s /usr/sbin/nologin ulya
sudo -u ulya mkdir /home/ulya/workspace && sudo chmod 700 /home/ulya
sudo setfacl -R -m u:admin:rwX,d:u:admin:rwX,d:u:ulya:rwX /home/ulya   # бот видит её папку
sudo setfacl -m u:ulya:--- /home/admin                                 # она — нет
sudo cp ~/.local/share/claude/versions/<версия> /opt/claude/claude     # CLI вне /home/admin
sudo -u ulya tee /home/ulya/workspace/CLAUDE.md < config/guest-CLAUDE.md >/dev/null  # память
printf '# Память\n\n_Пока пусто._\n' | sudo -u ulya tee /home/ulya/workspace/memory.md >/dev/null
```

`CLAUDE.md` в папке гостя подключает `memory.md` через `@memory.md` и велит Claude
вести там долговременную память (аналог памяти в приложении Claude): файл лежит в
папке гостя, гость видит его и может поправить сам.

Копия CLI в `/opt/claude` не обновляется сама — после обновления своего `claude`
скопируй его туда заново. `/login` доступен только владельцу: вход один на всех.

## /model и /effort

Выбор хранится у каждого пользователя свой (`data/sessions/user_<id>/prefs.json`)
и передаётся в CLI как `--model fable|opus|sonnet|haiku` (алиас = последняя версия
семейства) и `--effort low|medium|high|xhigh|max`. «По умолчанию» — флаг не передаётся.

## /settings

Кнопки: модель и effort (подменю — те же, что у /model и /effort), что бот
присылает в Telegram во время и после ответа, плюс ярлыки «Новый диалог» / «Диалоги» /
«Подключения» (вызывают `/reset`, `/switch`, `/connect`). Ключи в том же `prefs.json`,
значение по умолчанию не хранится:

- `tg_progress`: `text` (текст ответа по ходу в «⏳ Обрабатываю») | `timer` (только минуты);
- `tg_actions`: `full` (список действий) | `short` (одна строка + «Показать») | `off`;
- `tg_files`: `on` | `off` — сообщение «Файлы хода»; при `off` кнопки файлов уходят под список действий;
- `tg_voice`: `on` | `off` — эхо расшифровки голосового.

Веб-интерфейс эти ключи не читает. Меню команд «/» бот ставит сам при старте (`BOT_COMMANDS` в `src/main.py`).

## Веб-интерфейс (/otp)

Те же диалоги в браузере: https://a-maksimov.me/simplejack/apps/claude/ (код — `src/web/`).
Сервер aiohttp поднимается в том же процессе и event loop, что и бот (`post_init`),
слушает `127.0.0.1:8770`; nginx срезает префикс и проксирует (`proxy_buffering off` — ради SSE).

- **Вход.** `/otp` в боте выдаёт код из 6 эмодзи (живёт 5 минут, одноразовый, новый
  отменяет старый); на странице его набирают на циферблате 6×6. Каждая неверная попытка
  засчитывается всем живым кодам (5 — и они сгорают), плюс 10 неудач на IP за 15 минут.
  Сессия браузера — 30 дней, на диске только sha256 токена (`data/web_sessions.json`).
  Пускает тех же, кого бот: владельца и `GUEST_USERS`; убрали гостя — пропал и вход.
- **Живой процесс.** В отличие от бота (`claude -p` на сообщение), веб держит процесс
  CLI на диалог: `--input-format stream-json --permission-prompt-tool stdio
  --include-partial-messages`. Поэтому сообщение, отправленное посреди ответа,
  Claude подхватывает в том же ходе; разрешения и `AskUserQuestion` приходят
  карточками и ждут ответа, не обрывая ход; «Стоп» — control-запрос `interrupt`.
  После ответа процесс ждёт `WEB_IDLE_SECONDS` (180) и закрывается; живых не больше
  `WEB_MAX_LIVE` (2) — каждый ~250 МБ.
- **Подсказка продолжения.** CLI запускается с `--prompt-suggestions` и после ответа
  (не раньше второго в диалоге) шлёт `prompt_suggestion` — фронт показывает её
  в пустом поле ввода: Tab — вставить, Enter по пустому полю — отправить, на телефоне
  кнопка «Вставить». Без `CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION=1` CLI их глушит
  (неиспользованные подсказки, близость лимита); владельцу переменную ставит `live.py`,
  гостям — `/opt/claude/guest-claude` (sudo окружение не пропускает).
- **Картинки** (`api/file?path=…png|jpg|gif|webp`) открываются в окне поверх страницы, а не во
  вкладке: ←/→ и свайп листают картинки той же ленты или «Файлов диалога», клик по картинке —
  в натуральную величину, Esc / «назад» / свайп вниз — закрыть, Ctrl/⌘-клик — новая вкладка.
- **Время.** У каждого шага ответа (текст, инструмент) — `ts` в секундах epoch, у инструмента
  ещё `end`; веб показывает время шага, а у шагов от 5 с — и длительность. Старым сообщениям
  без `ts` у блоков — время сообщения (ISO, UTC сервера) в строке «Копировать».
- **Панель диалогов** тянется за правый край (200–600 px, `localStorage.sidebarWidth`),
  двойной щелчок по краю — исходные 272 px.
- **Общие диалоги.** Веб пишет в те же `data/sessions/user_<id>/<sid>.json`
  (`metadata.source="web"`) и запускает CLI с тем же session_id, так что контекст
  общий. Один диалог не может отвечать в двух местах сразу (`src/claude/busy.py`):
  бот перед запуском закрывает простаивающий веб-процесс или отказывает, если там идёт
  генерация. Чего бот не видел, он показывает сводкой «Пока ты был в вебе» перед
  следующим ответом в этом диалоге и после `/switch` (поле `tg_synced`).
  Веб не меняет активный диалог бота.
- **Права.** Владельцу — кнопки «Разрешить / Для этого диалога / Всегда / Отклонить»
  (те же `approved_tools` и `always_approved.json`, что в боте). Гости — как в боте,
  `--dangerously-skip-permissions` и изоляция ОС; файлы скачивают только из своей папки
  и только своими правами (`read_file_as`).

## Токен подписки у гостей

Гостевой Claude запускается как `sudo -u <гость> -H -- /opt/claude/guest-claude …`.
Лаунчер (root, 755) берёт `CLAUDE_CODE_OAUTH_TOKEN` из `~/.config/claude-bot/oauth-token`
гостя, а бот при старте раскладывает туда токен из своего окружения
(`users.sync_guest_tokens`, через stdin). Раньше токен шёл через
`sudo --preserve-env`, и sudo записывал его **значение** в journald и `auth.log`.
Ничего секретного в аргументы sudo не класть — они все попадают в лог.
Новый гость: лаунчер общий, файл токена появится после рестарта бота.

## Подключения (MCP): Notion и др.

`/connect` в боте → страница «Подключения» в вебе → OAuth сервиса. Код — `src/connect/`.

- **OAuth** (`oauth.py`): discovery по спецификации MCP Authorization, динамическая
  регистрация клиента (один раз, `data/connections/clients/`), PKCE. Токены —
  `data/connections/user_<id>/<provider>.json` (600, admin). Возврат —
  `…/apps/claude/oauth/<provider>/callback`; кука там не придёт (SameSite=Strict
  при кросс-сайтовом возврате), пользователя определяет одноразовый `state`.
- **Шлюз** (`gateway.py`): CLI получает `--mcp-config` с `http://127.0.0.1:8770/mcp/<p>`
  и одноразовым ключом запуска (`X-MCP-Run`); настоящий токен подставляет и
  обновляет шлюз. Конфиг гостя пишется в его `~/.config/claude-bot/` и удаляется
  после процесса. Снаружи `/mcp` закрыт (запрос с `X-Real-IP` от nginx → 403).
- **Права:** инструменты с `annotations.readOnlyHint` — без вопросов, остальные —
  подтверждение («Разрешить / В этом диалоге / Отклонить») в вебе карточкой или в
  Telegram сообщением, **и у гостей тоже** — их `--dangerously-skip-permissions`
  тут не помогает: без шлюза у Claude нет токена.
- Гостям добавляется `--strict-mcp-config`. Владельцу — нет: у него свои
  коннекторы claude.ai (из его входа в CLI), а гостевой `setup-token` их не тянет.
- Новый провайдер — запись в `oauth.PROVIDERS` (если у сервиса удалённый MCP с OAuth).
- **Google Drive / Docs / Sheets** — без удалённого MCP: сервер встроен в шлюз
  (`google_mcp.py`, REST API токеном пользователя, без отдельного процесса).
  OAuth-клиент — `GOOGLE_CLIENT_ID/SECRET` в `.env` (проект blin-blinsky, общий с
  cal-available в simplejack; redirect `…/apps/claude/oauth/google/callback`), scope
  `drive`. Инструменты: поиск, чтение (Doc → Markdown, Sheet → значения листов),
  создание документа из Markdown и таблицы, дописать/заменить в документе,
  записать/добавить строки в таблицу, папки, переименовать/переместить.
  **Удаления и смены доступа нет нарочно.** Сервисный аккаунт проекта для этого
  не годится: у него нет места на Диске, а личные файлы людей ему не видны.

## Мониторинг, заявки, лимиты, напоминания (src/ops)

- **Чат мониторинга:** `/monitor_here` (владелец, в группе) → `data/monitoring.json`. Бот пишет
  туда запуск, слетевший вход CLI, лимиты подписки, падения процессов, заявки на доступ.
  Независимый сторож `ops/watchdog.py` (systemd `sj-watchdog.timer`, раз в 3 мин, stdlib)
  проверяет ключевые юниты, `systemctl --failed`, ответы сайта, диск, память и перезагрузки —
  и сообщает даже о том, что лёг сам бот. Пишет при появлении/исчезновении проблемы,
  пока висит — раз в 2 часа. Claude и команды работают **только в личке**.
- **Заявки:** `/otp` от незнакомца → карточка «Разрешить / Запретить» в чат мониторинга.
  «Разрешить» → `sudo sh ops/add-guest.sh g_<ник>` (рецепт из «Гости»), гость пишется в
  `data/guests.json` (без правки `.env` и рестарта), ему кладётся токен и приходит код
  входа. Заявкой считается **любое** сообщение незнакомца в личку, не только `/otp`.
  Без ника: ключ гостя `id:<числовой id>`, unix-имя — имя латиницей; гостей из
  `guests.json` бот узнаёт по id, так что смена ника доступ не ломает.
- **Лимиты** (`usage.py`): каждый ход → `data/usage.jsonl` (токены, cost_usd по ценам API);
  загрузка окон 5 ч / 7 дней — из `rate_limit_event` CLI. Гостям новый ход не даём при
  ≥90% пятичасового окна до сброса; пороги 75/90/100% — в мониторинг. Гостям без /model
  по умолчанию Sonnet. Владельцу — `/usage` и «📊 Использование» в вебе.
- **Напоминания** (`reminders.py`): встроенный MCP `reminders` в шлюзе, есть у всех,
  без подтверждений. Пояс — prefs `tz` (Claude спрашивает город при первом напоминании).
  Повторы: каждый день / по будням / неделю / месяц. Доставка — в личку и пушем.
- **Google** дополнен Календарём (смотреть/создавать/менять/удалять) и Gmail (поиск,
  чтение, только черновики). Нужны Calendar API и Gmail API в проекте; подключённым
  раньше — переподключиться (веб это подсказывает).
- **Веб:** PWA (manifest, `sw.js` из корня приложения), веб-пуши «ответил / ждёт
  разрешения / напоминание» (VAPID в `data/vapid.json`; на iPhone — только с экрана
  «Домой»), поиск по всем диалогам.

## Голосовые (Groq)

Голосовые, кружки и аудиофайлы в боте и кнопка 🎤 в вебе расшифровываются через Groq
(`whisper-large-v3-turbo`, ~$0.04 за час аудио; `src/media/transcribe.py`, ключ `GROQ_API_KEY`).
Бот сначала показывает расшифровку («🎤 «…»»), потом отдаёт текст Claude; веб вставляет её
в поле ввода — можно поправить перед отправкой. Язык подсказывается из настроек Telegram /
браузера. Минуты — в `data/stt.jsonl`. Аудио уходит в Groq (сторонний сервис).

## Публикации (a-maksimov.me/docs/<token>)

«Опубликуй этот файл» → Claude вызывает встроенный инструмент `publish_file` (шлюз, с
подтверждением кнопкой) → снимок файла в `data/published/<token>/`, ссылка
`https://a-maksimov.me/docs/<token>`. Повторная публикация того же файла обновляет
содержимое под той же ссылкой; снять — `publish_revoke` или «🌐 Публикации» в вебе.

nginx отдаёт `/docs/<token>` сначала simplejack (ссылки trabajo yebuchee), на его 404 —
боту (`/pub/<token>`, `error_page 404 = @docs_claude`). Токены случайные, не пересекаются.

Отдача (`src/ops/publish.py`): Markdown — статичной страницей (CSP `default-src 'none'`),
HTML/SVG — с CSP `sandbox` без `allow-same-origin` (скрипты работают, но не от имени
зрителя на нашем домене, где у него кука входа), PDF и картинки — в браузере, прочее —
скачиванием. Везде `X-Robots-Tag: noindex`. Гость публикует только из своей папки и своими правами.

## Навыки (skills) для всех

Общие навыки Claude лежат в `/opt/claude-skills/<имя>` (root, только чтение — Claude
гостя не может их испортить или «обновить»), каждому пользователю — ссылки в
`~/.claude/skills/` (`ops/link-skills.sh`; для новых гостей вызывается из
`add-guest.sh`). Навык подхватывается сам по смыслу запроса. Обновление —
`sj-skills-update.timer` (пн 05:00, `ops/update_skills.py`), о новой версии — в
мониторинг. Сейчас: [ex-ussr-kinship-research](https://github.com/DenisSergeevitch/ex-ussr-kinship-research)
(генеалогия). Добавить навык: `sudo git clone <repo> /opt/claude-skills/<имя>`, затем
`link-skills.sh` для всех.

Всем в `--append-system-prompt` (executor `_COMMON_PROMPT`/`_CHANNEL_PROMPT`): нет
браузера — предлагать пользователю открыть сайт с входом/капчей самому; навыки не
обновлять; отчёты можно публиковать; в Telegram ответ ≤30 мин — долгое предлагать
делать в вебе. На 95% пятичасового окна идущие ответы гостей прерываются
(`usage.interrupt_hooks`, веб и бот).

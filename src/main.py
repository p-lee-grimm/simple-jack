"""Main entry point for the Telegram bot."""

import sys

from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters
)
from telegram.request import HTTPXRequest

# Validate configuration early so a missing/invalid .env gives a clear error
# message rather than a raw pydantic ValidationError traceback on stderr.
try:
    from config.settings import settings
except Exception as e:
    print(f"[FATAL] Configuration error — check your .env file: {e}", file=sys.stderr)
    sys.exit(1)

from src.bot.handlers import (
    start_command,
    help_command,
    reset_command,
    switch_command,
    login_command,
    cancel_login_command,
    model_command,
    effort_command,
    settings_command,
    settings_button_callback,
    actions_expand_callback,
    otp_command,
    otp_new_callback,
    connect_command,
    monitor_here_command,
    usage_command,
    pref_button_callback,
    switch_page_callback,
    text_message_handler,
    photo_handler,
    document_handler,
    voice_handler,
    stop_button_callback,
    permission_button_callback,
    question_button_callback,
    file_button_callback,
    file_page_callback,
)
from src.bot.filters import allowed_user_filter, owner_filter
from src.bot.users import all_usernames, sync_guest_tokens
from src.ops import access, monitor, sia
from src.ops.background import start_background
from src.utils.logger import setup_logger


logger = setup_logger(__name__)

BOT_COMMANDS = [
    ("start", "показать приветственное сообщение"),
    ("help", "справка"),
    ("reset", "начать новый диалог"),
    ("switch", "список сессий / переключиться"),
    ("settings", "настройки: модель, effort, что присылать"),
    ("otp", "код для входа в веб-интерфейс"),
    ("connect", "подключить Notion и другие сервисы"),
]


def main():
    """Initialize and run the bot."""
    logger.info("Starting Telegram bot...")
    logger.info(f"Allowed usernames: {', '.join(all_usernames())}")
    logger.info(f"Claude CLI path: {settings.claude_cli_path}")
    logger.info(f"Workspace directory: {settings.workspace_dir}")
    sync_guest_tokens()

    # Create application with retry logic for network errors
    request = HTTPXRequest(
        connection_pool_size=8,
        read_timeout=20.0,
        write_timeout=20.0,
        connect_timeout=10.0,
        pool_timeout=5.0,
    )
    builder = (
        Application.builder()
        .token(settings.telegram_bot_token)
        .request(request)
        .concurrent_updates(True)
    )
    if settings.telegram_local_mode:
        # локальный Bot API сервер отдаёт файлы без потолка в 20 МБ
        builder = (
            builder
            .base_url(settings.telegram_api_base_url)
            .base_file_url(settings.telegram_api_base_file_url)
            .local_mode(True)
        )
        logger.info(f"Local Bot API server: {settings.telegram_api_base_url}")
    logger.info(f"Max incoming file size: {settings.max_download_mb} MB")
    async def _post_init(app):
        monitor.set_app(app)
        try:  # меню «/» в Telegram — раньше задавалось в BotFather
            await app.bot.set_my_commands(BOT_COMMANDS)
        except Exception as e:
            logger.warning(f"set_my_commands failed: {e}")
        if settings.web_enabled:
            # веб-интерфейс живёт в том же event loop: общие сессии и блокировки без IPC
            from src.web import server as web_server
            await web_server.start()
        await start_background(app)
        await monitor.notify("🤖 Бот запущен")

    async def _post_shutdown(app):
        if settings.web_enabled:
            from src.web import server as web_server
            await web_server.stop_server()

    builder = builder.post_init(_post_init).post_shutdown(_post_shutdown)
    application = builder.build()

    # Всё — только в личке: в группах (чат мониторинга) Claude не отвечает,
    # а /otp не светит код всем участникам.
    private = filters.ChatType.PRIVATE
    allowed = allowed_user_filter & private

    # Register command handlers (with user filter)
    application.add_handler(
        CommandHandler("start", start_command, filters=allowed)
    )
    application.add_handler(
        CommandHandler("help", help_command, filters=allowed)
    )
    application.add_handler(
        CommandHandler("reset", reset_command, filters=allowed)
    )
    application.add_handler(
        CommandHandler("switch", switch_command, filters=allowed)
    )
    application.add_handler(
        CommandHandler("login", login_command, filters=owner_filter & private)
    )
    application.add_handler(
        CommandHandler("cancel_login", cancel_login_command, filters=owner_filter & private)
    )
    application.add_handler(
        CommandHandler("model", model_command, filters=allowed)
    )
    application.add_handler(
        CommandHandler("otp", otp_command, filters=allowed)
    )
    application.add_handler(
        CommandHandler("connect", connect_command, filters=allowed)
    )
    application.add_handler(
        CommandHandler("effort", effort_command, filters=allowed)
    )
    application.add_handler(
        CommandHandler("settings", settings_command, filters=allowed)
    )

    # Чат мониторинга назначает владелец — прямо в этом чате
    application.add_handler(CommandHandler("monitor_here", monitor_here_command, filters=owner_filter))
    application.add_handler(CommandHandler("usage", usage_command, filters=owner_filter & private))
    # /otp от незнакомца — заявка на доступ в чат мониторинга
    application.add_handler(CommandHandler("otp", access.unknown_otp, filters=private & ~allowed_user_filter))
    application.add_handler(CallbackQueryHandler(access.decision, pattern="^acc_"))
    # Заявки на вход в кабинет группы (/home/admin/sia) — кнопки шлёт сам кабинет
    application.add_handler(CallbackQueryHandler(sia.decision, pattern="^sia_"))
    application.add_handler(CallbackQueryHandler(otp_new_callback, pattern="^otp_new$"))

    # Register callback query handlers (for inline buttons)
    application.add_handler(
        CallbackQueryHandler(stop_button_callback, pattern="^stop_")
    )
    application.add_handler(
        CallbackQueryHandler(permission_button_callback, pattern="^perm_")
    )
    application.add_handler(
        CallbackQueryHandler(question_button_callback, pattern="^q_")
    )
    application.add_handler(
        CallbackQueryHandler(switch_page_callback, pattern="^sw_")
    )
    application.add_handler(
        CallbackQueryHandler(file_button_callback, pattern="^f_")
    )
    application.add_handler(
        CallbackQueryHandler(file_page_callback, pattern="^fp_")
    )
    application.add_handler(
        CallbackQueryHandler(pref_button_callback, pattern="^pref_")
    )
    application.add_handler(
        CallbackQueryHandler(settings_button_callback, pattern="^set_")
    )
    application.add_handler(
        CallbackQueryHandler(actions_expand_callback, pattern="^act_")
    )

    # Register message handlers (with user filter)
    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & allowed,
            text_message_handler
        )
    )
    application.add_handler(
        MessageHandler(
            filters.PHOTO & allowed,
            photo_handler
        )
    )
    application.add_handler(
        MessageHandler(
            filters.Document.ALL & allowed,
            document_handler
        )
    )

    application.add_handler(
        MessageHandler(
            (filters.VOICE | filters.VIDEO_NOTE | filters.AUDIO) & allowed,
            voice_handler
        )
    )

    # Незнакомец написал что угодно в личку (мама не знает про /otp и у неё нет ника) —
    # тоже заявка на доступ. Последним: свои сюда не попадают.
    # Служебные сообщения — не заявка: бот общий с входом на сайт simplejack, и
    # виджет «Войти через Telegram» (request-access=write) шлёт боту служебное
    # write_access_allowed от каждого, кто впервые залогинился в любом приложении.
    application.add_handler(MessageHandler(
        private & ~allowed_user_filter & ~filters.StatusUpdate.ALL, access.unknown_otp))

    logger.info("Bot initialized, starting polling...")

    # Run the bot
    application.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()

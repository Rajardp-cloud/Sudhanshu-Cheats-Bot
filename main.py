from __future__ import annotations

import asyncio
import logging

from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault

from bot import create_router
from config import Settings, load_settings
from db import Database
from webhook import create_webhook_app

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger(__name__)


async def _configure_bot_commands(bot: Bot, settings: Settings) -> None:
    """Keep admin commands hidden from normal users and visible only in admin chats."""
    user_commands = [
        BotCommand(command="start", description="Open store menu & buy"),
        BotCommand(command="cancel", description="Cancel current action"),
    ]
    admin_commands = [
        BotCommand(command="start", description="Open store menu & buy"),
        BotCommand(command="admin", description="Admin panel & stats"),
        BotCommand(command="send", description="Upload & send file to approved Order IDs"),
        BotCommand(command="approved", description="List approved Order IDs"),
        BotCommand(command="approve", description="Manually approve an Order ID"),
        BotCommand(command="maintenance", description="Toggle or edit server maintenance mode"),
        BotCommand(command="addtx", description="Log bank UTR manually"),
        BotCommand(command="products", description="View active products"),
        BotCommand(command="cancel", description="Cancel current action"),
    ]

    try:
        await bot.set_my_commands(user_commands, scope=BotCommandScopeDefault())
    except Exception:
        logger.warning("Failed setting default bot commands", exc_info=True)

    for admin_id in settings.admin_ids:
        try:
            await bot.set_my_commands(admin_commands, scope=BotCommandScopeChat(chat_id=admin_id))
        except Exception:
            logger.warning("Failed setting admin commands for chat %s", admin_id, exc_info=True)


async def main() -> None:
    settings = load_settings()
    db = Database(settings.db_path)

    bot = Bot(token=settings.bot_token)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(create_router(settings, db))

    webhook_app = create_webhook_app(bot, db, settings)
    runner = web.AppRunner(webhook_app)
    await runner.setup()
    site = web.TCPSite(runner, host=settings.webhook_host, port=settings.webhook_port)
    await site.start()

    logger.info(
        "Webhook server listening on http://%s:%s/webhook/payment",
        settings.webhook_host,
        settings.webhook_port,
    )
    logger.info("Starting Telegram bot polling for %s...", settings.store_name)

    try:
        await bot.delete_webhook(drop_pending_updates=False)
        await _configure_bot_commands(bot, settings)
        await dp.start_polling(bot)
    finally:
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Bot stopped.")

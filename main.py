from __future__ import annotations

import asyncio
import logging

from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    MenuButtonCommands,
)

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
    """Keep separate Menu command lists for normal users vs admins."""
    user_commands = [
        BotCommand(command="start", description="Open store & buy packages"),
        BotCommand(command="menu", description="Show product menu"),
        BotCommand(command="orders", description="Check your recent orders"),
        BotCommand(command="help", description="Payment & delivery guide"),
        BotCommand(command="cancel", description="Cancel current action"),
    ]
    admin_commands = [
        BotCommand(command="admin", description="Open Admin Panel & stats"),
        BotCommand(command="commands", description="Admin Command Sheet"),
        BotCommand(command="send", description="Upload & send file to approved Order IDs"),
        BotCommand(command="approved", description="List approved Order IDs"),
        BotCommand(command="approve", description="Manually approve an Order ID"),
        BotCommand(command="maintenance", description="Server maintenance ON/OFF & message"),
        BotCommand(command="addtx", description="Log bank UTR manually"),
        BotCommand(command="products", description="View active products & prices"),
        BotCommand(command="start", description="Open store menu"),
        BotCommand(command="menu", description="Show product menu"),
        BotCommand(command="orders", description="View orders"),
        BotCommand(command="cancel", description="Cancel current action"),
    ]

    for scope in (BotCommandScopeDefault(), BotCommandScopeAllPrivateChats()):
        try:
            await bot.set_my_commands(user_commands, scope=scope)
        except Exception:
            logger.warning("Failed setting user bot commands for scope %s", scope, exc_info=True)

    try:
        await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except Exception:
        logger.warning("Failed setting default chat menu button", exc_info=True)

    for admin_id in settings.admin_ids:
        try:
            await bot.set_my_commands(admin_commands, scope=BotCommandScopeChat(chat_id=admin_id))
            await bot.set_chat_menu_button(chat_id=admin_id, menu_button=MenuButtonCommands())
        except Exception:
            logger.warning("Failed setting admin commands/menu for chat %s", admin_id, exc_info=True)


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

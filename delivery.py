from __future__ import annotations

import logging
from pathlib import Path

from aiogram import Bot
from aiogram.types import FSInputFile

from config import BASE_DIR, Settings, format_inr, get_product
from db import Order

logger = logging.getLogger(__name__)


async def deliver_order(
    bot: Bot,
    settings: Settings,
    order: Order,
    verification_label: str,
) -> None:
    """Send purchased item to the user and notify all admins."""
    product = get_product(order.product_id, settings.products_path)
    header = (
        f"✅ <b>Payment Verified!</b>\n"
        f"• <b>Order ID:</b> <code>{order.order_id}</code>\n"
        f"• <b>Item:</b> {order.product_name}\n"
        f"• <b>Amount:</b> {format_inr(order.amount)}\n"
    )
    if order.utr:
        header += f"• <b>UTR:</b> <code>{order.utr}</code>\n"

    if product is None:
        await bot.send_message(
            chat_id=order.user_id,
            text=header + "\n⚠️ Product configuration missing. Admin has been notified and will send your item shortly.",
            parse_mode="HTML",
        )
        await _notify_admins(
            bot,
            settings,
            f"⚠️ <b>Order Verified, But Product Not Found in products.json!</b>\n"
            f"Order: <code>{order.order_id}</code> | User: <code>{order.user_id}</code> | Product ID: <code>{order.product_id}</code>",
        )
        return

    try:
        if product.delivery_type == "file":
            file_path = (BASE_DIR / product.delivery_content).resolve()
            if file_path.exists() and file_path.is_file():
                await bot.send_document(
                    chat_id=order.user_id,
                    document=FSInputFile(file_path),
                    caption=header + "\n📦 Your file is attached above.",
                    parse_mode="HTML",
                )
            else:
                await bot.send_message(
                    chat_id=order.user_id,
                    text=header + "\n⏳ Delivery file is being prepared by Admin. You will receive it shortly.",
                    parse_mode="HTML",
                )
                await _notify_admins(
                    bot,
                    settings,
                    f"⚠️ <b>Missing deliverable file:</b> <code>{file_path}</code> for order <code>{order.order_id}</code>",
                )
        else:
            body = f"\n🎁 <b>Your Access / Delivery:</b>\n{product.delivery_content}"
            await bot.send_message(
                chat_id=order.user_id,
                text=header + body,
                parse_mode="HTML",
                disable_web_page_preview=False,
            )
    except Exception as exc:
        logger.exception("Failed delivering order %s to user %s", order.order_id, order.user_id)
        await _notify_admins(
            bot,
            settings,
            f"❌ Failed to message user <code>{order.user_id}</code> for order <code>{order.order_id}</code>: {exc}",
        )
        return

    user_handle = f"@{order.username}" if order.username else order.full_name
    await _notify_admins(
        bot,
        settings,
        (
            f"💰 <b>Order Delivered ({verification_label})</b>\n"
            f"• <b>Order:</b> <code>{order.order_id}</code>\n"
            f"• <b>User:</b> {user_handle} (<code>{order.user_id}</code>)\n"
            f"• <b>Product:</b> {order.product_name} ({format_inr(order.amount)})\n"
            f"• <b>UTR:</b> <code>{order.utr or 'N/A'}</code>"
        ),
    )


async def _notify_admins(bot: Bot, settings: Settings, text: str) -> None:
    for admin_id in settings.admin_ids:
        try:
            await bot.send_message(chat_id=admin_id, text=text, parse_mode="HTML")
        except Exception:
            logger.warning("Could not notify admin %s", admin_id, exc_info=True)

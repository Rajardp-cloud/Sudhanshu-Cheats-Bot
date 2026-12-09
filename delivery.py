from __future__ import annotations

import html
import logging
from typing import Optional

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
    """Send purchased item (or approval confirmation for manual-delivery products) to the user and notify admins."""
    product = get_product(order.product_id, settings.products_path)
    safe_product_name = html.escape(order.product_name)
    header = (
        f"✅ <b>Payment Verified &amp; Order Approved!</b>\n"
        f"• <b>Order ID:</b> <code>{order.order_id}</code>\n"
        f"• <b>Item:</b> {safe_product_name}\n"
        f"• <b>Amount:</b> {format_inr(order.amount)}\n"
    )
    if order.utr:
        header += f"• <b>UTR:</b> <code>{html.escape(order.utr)}</code>\n"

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
            f"Order: <code>{order.order_id}</code> | User: <code>{order.user_id}</code> | Product ID: <code>{html.escape(order.product_id)}</code>",
        )
        return

    try:
        if product.delivery_type == "manual":
            await bot.send_message(
                chat_id=order.user_id,
                text=(
                    header
                    + "\n⏳ <b>Order Approved — File Delivery Pending</b>\n"
                    f"Admin aapke Order ID <code>{order.order_id}</code> par file upload karke bhejenge. "
                    "Kripya thoda intezaar karein."
                ),
                parse_mode="HTML",
            )
            user_handle = f"@{html.escape(order.username)}" if order.username else html.escape(order.full_name)
            await _notify_admins(
                bot,
                settings,
                (
                    f"💰 <b>Order Approved — Ready for File Delivery ({html.escape(verification_label)})</b>\n"
                    f"• <b>Order ID:</b> <code>{order.order_id}</code>\n"
                    f"• <b>User:</b> {user_handle} (<code>{order.user_id}</code>)\n"
                    f"• <b>Product:</b> {safe_product_name} ({format_inr(order.amount)})\n"
                    f"• <b>UTR:</b> <code>{html.escape(order.utr or 'N/A')}</code>\n\n"
                    f"📤 File bhejne ke liye <code>/send</code> chalayein aur Order ID <code>{order.order_id}</code> daalein."
                ),
            )
            return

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
                    f"⚠️ <b>Missing deliverable file:</b> <code>{html.escape(str(file_path))}</code> for order <code>{order.order_id}</code>",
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
            f"❌ Failed to message user <code>{order.user_id}</code> for order <code>{order.order_id}</code>: {html.escape(str(exc))}",
        )
        return

    user_handle = f"@{html.escape(order.username)}" if order.username else html.escape(order.full_name)
    await _notify_admins(
        bot,
        settings,
        (
            f"💰 <b>Order Delivered ({html.escape(verification_label)})</b>\n"
            f"• <b>Order:</b> <code>{order.order_id}</code>\n"
            f"• <b>User:</b> {user_handle} (<code>{order.user_id}</code>)\n"
            f"• <b>Product:</b> {safe_product_name} ({format_inr(order.amount)})\n"
            f"• <b>UTR:</b> <code>{html.escape(order.utr or 'N/A')}</code>"
        ),
    )


async def send_admin_payload_to_order(
    bot: Bot,
    order: Order,
    media_type: str,
    file_id: Optional[str] = None,
    text_content: Optional[str] = None,
) -> None:
    """Send an admin-uploaded file or message to an approved order's user."""
    header = (
        f"📦 <b>Order Delivery</b>\n"
        f"• <b>Order ID:</b> <code>{order.order_id}</code>\n"
        f"• <b>Item:</b> {html.escape(order.product_name)}"
    )
    extra = f"\n\n{html.escape(text_content.strip())}" if text_content and text_content.strip() else ""
    caption = header + extra

    if media_type == "text":
        await bot.send_message(
            chat_id=order.user_id,
            text=caption,
            parse_mode="HTML",
            disable_web_page_preview=False,
        )
        return

    if not file_id:
        raise ValueError(f"file_id is required for media_type={media_type}")

    # Telegram media captions have a 1024-char limit; send full text separately if needed.
    send_caption = caption if len(caption) <= 1024 else header
    overflow_text = extra.strip() if len(caption) > 1024 else None

    if media_type == "document":
        await bot.send_document(
            chat_id=order.user_id,
            document=file_id,
            caption=send_caption,
            parse_mode="HTML",
        )
    elif media_type == "photo":
        await bot.send_photo(
            chat_id=order.user_id,
            photo=file_id,
            caption=send_caption,
            parse_mode="HTML",
        )
    elif media_type == "video":
        await bot.send_video(
            chat_id=order.user_id,
            video=file_id,
            caption=send_caption,
            parse_mode="HTML",
        )
    elif media_type == "audio":
        await bot.send_audio(
            chat_id=order.user_id,
            audio=file_id,
            caption=send_caption,
            parse_mode="HTML",
        )
    else:
        raise ValueError(f"Unsupported media_type: {media_type}")

    if overflow_text:
        await bot.send_message(
            chat_id=order.user_id,
            text=overflow_text,
            parse_mode="HTML",
        )


async def _notify_admins(bot: Bot, settings: Settings, text: str) -> None:
    for admin_id in settings.admin_ids:
        try:
            await bot.send_message(chat_id=admin_id, text=text, parse_mode="HTML")
        except Exception:
            logger.warning("Could not notify admin %s", admin_id, exc_info=True)

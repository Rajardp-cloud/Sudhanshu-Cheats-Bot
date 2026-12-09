from __future__ import annotations

import html
import logging
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)

from config import Settings, format_inr, get_product, load_products
from db import Database, Order
from delivery import deliver_order, send_admin_payload_to_order
from parser import extract_user_utr, normalize_utr

logger = logging.getLogger(__name__)


class PaymentStates(StatesGroup):
    waiting_for_proof = State()


class AdminStates(StatesGroup):
    waiting_for_send_file = State()
    waiting_for_send_order_ids = State()
    waiting_for_maintenance_msg = State()


class MaintenanceMiddleware(BaseMiddleware):
    """Block non-admin users with the configured maintenance notice when maintenance mode is ON."""

    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user") or getattr(event, "from_user", None)
        if user and user.id in self.settings.admin_ids:
            return await handler(event, data)

        if not self.db.is_maintenance_enabled():
            return await handler(event, data)

        msg_text = html.escape(self.db.get_maintenance_message())
        notice = f"🚧 <b>Server Under Maintenance</b>\n\n{msg_text}"

        if isinstance(event, CallbackQuery):
            try:
                await event.answer("🚧 Server is currently under maintenance.", show_alert=True)
            except Exception:
                pass
            if event.message:
                try:
                    await event.message.answer(notice, parse_mode="HTML")
                except Exception:
                    pass
            return None

        if isinstance(event, Message):
            await event.answer(notice, parse_mode="HTML")
            return None

        return None


def _main_menu_keyboard(settings: Settings) -> InlineKeyboardMarkup:
    products = load_products(settings.products_path)
    rows = [
        [
            InlineKeyboardButton(
                text=f"🛒 {p.name} — {format_inr(p.price)}",
                callback_data=f"buy:{p.id}",
            )
        ]
        for p in products
    ]
    rows.append([InlineKeyboardButton(text="📦 My Orders", callback_data="my_orders")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _payment_keyboard(order_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ I Have Paid (Submit UTR)", callback_data=f"paid:{order_id}")],
            [
                InlineKeyboardButton(text="❌ Cancel Order", callback_data=f"cancel:{order_id}"),
                InlineKeyboardButton(text="🏠 Menu", callback_data="back_menu"),
            ],
        ]
    )


def _admin_decision_keyboard(order_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Approve ✅", callback_data=f"adm_ok:{order_id}"),
                InlineKeyboardButton(text="Reject ❌", callback_data=f"adm_no:{order_id}"),
            ]
        ]
    )


def _admin_panel_keyboard(maintenance_on: bool) -> InlineKeyboardMarkup:
    maint_label = "🚧 Maintenance: ON" if maintenance_on else "🟢 Maintenance: OFF"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📤 Send File to Order(s)", callback_data="adm_send"),
                InlineKeyboardButton(text="✅ Approved Orders", callback_data="adm_approved"),
            ],
            [
                InlineKeyboardButton(text=maint_label, callback_data="adm_maint_menu"),
                InlineKeyboardButton(text="📋 Products", callback_data="adm_products"),
            ],
            [
                InlineKeyboardButton(text="📜 Command Sheet", callback_data="adm_commands"),
            ],
        ]
    )


def _maintenance_keyboard(enabled: bool) -> InlineKeyboardMarkup:
    toggle_text = "🟢 Turn OFF Maintenance" if enabled else "🔴 Turn ON Maintenance"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=toggle_text, callback_data="adm_maint_toggle")],
            [InlineKeyboardButton(text="✏️ Edit Maintenance Message", callback_data="adm_maint_edit_msg")],
            [InlineKeyboardButton(text="⬅️ Back to Admin Panel", callback_data="adm_panel")],
        ]
    )


def _parse_order_ids(raw_text: str) -> List[str]:
    tokens = re.split(r"[\s,;]+", raw_text.strip())
    result: List[str] = []
    seen: set[str] = set()
    for token in tokens:
        cleaned = token.strip().upper()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def create_router(settings: Settings, db: Database) -> Router:
    router = Router()

    maintenance_mw = MaintenanceMiddleware(settings, db)
    router.message.outer_middleware(maintenance_mw)
    router.callback_query.outer_middleware(maintenance_mw)

    async def _send_admin_review(bot: Bot, order: Order, note: str) -> None:
        user_tag = f"@{html.escape(order.username)}" if order.username else html.escape(order.full_name)
        caption = (
            f"🔔 <b>Payment Verification Needed</b>\n"
            f"• <b>Order:</b> <code>{order.order_id}</code>\n"
            f"• <b>User:</b> {user_tag} (<code>{order.user_id}</code>)\n"
            f"• <b>Product:</b> {html.escape(order.product_name)}\n"
            f"• <b>Amount:</b> {format_inr(order.amount)}\n"
            f"• <b>UTR:</b> <code>{html.escape(order.utr or 'Not provided')}</code>\n"
            f"• <b>Note:</b> {html.escape(note)}"
        )
        kb = _admin_decision_keyboard(order.order_id)
        for admin_id in settings.admin_ids:
            try:
                if order.screenshot_file_id:
                    await bot.send_photo(
                        chat_id=admin_id,
                        photo=order.screenshot_file_id,
                        caption=caption,
                        reply_markup=kb,
                        parse_mode="HTML",
                    )
                else:
                    await bot.send_message(
                        chat_id=admin_id,
                        text=caption,
                        reply_markup=kb,
                        parse_mode="HTML",
                    )
            except Exception:
                logger.warning("Failed sending admin review to %s", admin_id, exc_info=True)

    def _build_admin_panel_text() -> tuple[str, bool]:
        stats = db.get_stats()
        pending = db.list_pending_orders(limit=10)
        maint_on = db.is_maintenance_enabled()
        maint_badge = "🔴 <b>ON</b>" if maint_on else "🟢 <b>OFF</b>"
        text = (
            f"🛠 <b>{html.escape(settings.store_name)} — Admin Panel</b>\n"
            f"• Server Maintenance: {maint_badge}\n\n"
            f"• Total Orders: <b>{stats['total_orders']}</b>\n"
            f"• Verified (Approved): <b>{stats['verified_orders']}</b>\n"
            f"• Pending Review: <b>{stats['pending_orders']}</b>\n"
            f"• Bank Tx Logged: <b>{stats['tx_count']}</b>\n"
            f"• Total Verified Revenue: <b>{format_inr(stats['revenue'])}</b>\n\n"
            "<b>Admin Commands:</b>\n"
            "• <code>/commands</code> — Full Admin Command Sheet dekhein\n"
            "• <code>/send</code> — File upload karke approved Order ID(s) ko bhejein\n"
            "• <code>/approved</code> — Approved Order IDs ki list dekhein\n"
            "• <code>/approve &lt;ORDER_ID&gt;</code> — Order manually approve karein\n"
            "• <code>/maintenance</code> — Server maintenance ON/OFF &amp; message set karein\n"
            "• <code>/addtx &lt;amount&gt; &lt;utr&gt;</code> — Bank tx manually log &amp; match karein\n"
            "• <code>/products</code> — Active products dekhein\n"
        )
        if pending:
            text += "\n<b>Pending / Awaiting Orders:</b>\n"
            for o in pending[:5]:
                text += (
                    f"• <code>{o.order_id}</code> | {html.escape(o.product_name)} "
                    f"({format_inr(o.amount)}) | UTR: <code>{html.escape(o.utr or '-')}</code> | {o.status}\n"
                )
        return text, maint_on

    def _build_approved_orders_text(limit: int = 15) -> str:
        approved = db.list_approved_orders(limit=limit)
        if not approved:
            return "✅ Abhi koi approved (verified) order nahi hai."
        lines = ["✅ <b>Approved Orders (Tap Order ID to copy):</b>\n"]
        for o, delivery_count in approved:
            user_tag = f"@{html.escape(o.username)}" if o.username else html.escape(o.full_name)
            deliv_badge = f"✅ Sent ({delivery_count}x)" if delivery_count > 0 else "⏳ Pending File"
            lines.append(
                f"• <code>{o.order_id}</code> — {html.escape(o.product_name)} ({format_inr(o.amount)}) "
                f"| {user_tag} | {deliv_badge}"
            )
        lines.append("\n📤 File bhejne ke liye <code>/send</code> use karein.")
        return "\n".join(lines)

    def _build_maintenance_text() -> tuple[str, bool]:
        enabled = db.is_maintenance_enabled()
        msg = db.get_maintenance_message()
        status_str = "🔴 <b>ON (Users blocked with maintenance notice)</b>" if enabled else "🟢 <b>OFF (Bot live for users)</b>"
        text = (
            f"🚧 <b>Server Maintenance Settings</b>\n\n"
            f"• <b>Status:</b> {status_str}\n"
            f"• <b>Current Message:</b>\n<blockquote>{html.escape(msg)}</blockquote>\n\n"
            "<b>Quick Commands:</b>\n"
            "• <code>/maintenance on</code> / <code>/maintenance off</code>\n"
            "• <code>/maintenance msg &lt;aapka message&gt;</code>"
        )
        return text, enabled

    async def _deliver_payload_to_order_ids(
        bot: Bot,
        admin_id: int,
        order_ids: List[str],
        media_type: str,
        file_id: Optional[str],
        file_name: Optional[str],
        text_content: Optional[str],
    ) -> str:
        delivered_lines: List[str] = []
        skipped_lines: List[str] = []

        for oid in order_ids:
            order = db.get_order(oid)
            if not order:
                skipped_lines.append(f"• <code>{html.escape(oid)}</code> — Order nahi mila")
                continue
            if order.status != "verified":
                skipped_lines.append(
                    f"• <code>{order.order_id}</code> — Approved nahi hai (status: <b>{html.escape(order.status)}</b>)"
                )
                continue

            try:
                await send_admin_payload_to_order(
                    bot=bot,
                    order=order,
                    media_type=media_type,
                    file_id=file_id,
                    text_content=text_content,
                )
                db.record_order_delivery(
                    order_id=order.order_id,
                    admin_id=admin_id,
                    media_type=media_type,
                    file_id=file_id,
                    file_name=file_name,
                    text_content=text_content,
                )
                user_tag = f"@{html.escape(order.username)}" if order.username else html.escape(order.full_name)
                delivered_lines.append(
                    f"• <code>{order.order_id}</code> → {user_tag} ({html.escape(order.product_name)})"
                )
            except Exception as exc:
                logger.exception("Failed sending admin payload for order %s", order.order_id)
                skipped_lines.append(f"• <code>{order.order_id}</code> — Send failed: {html.escape(str(exc))}")

        parts: List[str] = [
            f"📊 <b>Delivery Summary</b> (Delivered: <b>{len(delivered_lines)}</b> | Skipped: <b>{len(skipped_lines)}</b>)"
        ]
        if delivered_lines:
            parts.append("\n✅ <b>Delivered To:</b>\n" + "\n".join(delivered_lines))
        if skipped_lines:
            parts.append("\n⚠️ <b>Skipped (Sirf Approved Orders ko hi send hota hai):</b>\n" + "\n".join(skipped_lines))
        return "\n".join(parts)

    def _build_admin_command_sheet_text() -> str:
        return (
            f"📜 <b>{html.escape(settings.store_name)} — Admin Command Sheet</b>\n"
            "<i>(Yeh commands sirf Admin ko show hote hain)</i>\n\n"
            "<b>🛠 Panel &amp; Orders:</b>\n"
            "• <code>/admin</code> — Admin Panel, stats aur quick buttons kholein\n"
            "• <code>/approved</code> — Approved (verified) Order IDs ki list dekhein\n"
            "• <code>/approve ORD-XXXXXX</code> — Kisi pending order ko manually approve karein\n"
            "• <code>/products</code> — Active products aur prices dekhein\n\n"
            "<b>📤 File Upload &amp; Delivery:</b>\n"
            "• <code>/send</code> — File/text upload karke ek ya multiple approved Order IDs ko bhejein\n"
            "• <code>/send ORD-111 ORD-222</code> — Direct Order IDs select karke file bhejein\n\n"
            "<b>💳 Bank / Payment:</b>\n"
            "• <code>/addtx 199 412345678901</code> — Bank UTR manually log &amp; auto-match karein\n\n"
            "<b>🚧 Server Maintenance:</b>\n"
            "• <code>/maintenance</code> — Maintenance status aur buttons kholein\n"
            "• <code>/maintenance on</code> / <code>/maintenance off</code> — ON ya OFF karein\n"
            "• <code>/maintenance on &lt;message&gt;</code> — Custom message ke saath ON karein\n"
            "• <code>/maintenance msg &lt;message&gt;</code> — Maintenance message update karein\n\n"
            "<b>👤 General:</b>\n"
            "• <code>/start</code> | <code>/menu</code> | <code>/orders</code> | <code>/cancel</code>"
        )

    def _build_user_help_text() -> str:
        return (
            f"ℹ️ <b>{html.escape(settings.store_name)} — User Commands &amp; Guide</b>\n\n"
            "• <code>/start</code> — Store menu kholein aur package select karein\n"
            "• <code>/menu</code> — Products list dubara dekhein\n"
            "• <code>/orders</code> — Apne recent orders aur unka status check karein\n"
            "• <code>/help</code> — Guide aur commands dekhein\n"
            "• <code>/cancel</code> — Ongoing step cancel karein\n\n"
            "<b>Payment Steps:</b>\n"
            "1. Package select karein aur QR par exact amount pay karein.\n"
            "2. <b>✅ I Have Paid (Submit UTR)</b> par click karke 12-digit UTR bhejein.\n"
            "3. Payment approve hone ke baad aapko aapke Order ID par delivery mil jayegi."
        )

    # ---------------- Common & User Commands ----------------

    @router.message(Command("cancel"))
    async def cmd_cancel(message: Message, state: FSMContext) -> None:
        current = await state.get_state()
        await state.clear()
        if current:
            await message.answer("✅ Action cancel kar diya gaya.")
        else:
            await message.answer("Koi active action nahi chal raha.")

    @router.message(CommandStart())
    async def cmd_start(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer(
            (
                f"👋 Welcome to <b>{html.escape(settings.store_name)}</b>!\n\n"
                "Neeche diye gaye options me se apna package chunein. "
                "Har option par aapko payment QR milega, aur payment ke baad UTR daalne par verification hoga:"
            ),
            reply_markup=_main_menu_keyboard(settings),
            parse_mode="HTML",
        )

    @router.message(Command("menu"))
    async def cmd_menu(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer(
            f"🏠 <b>{html.escape(settings.store_name)} — Store Menu</b>\nApna option chunein:",
            reply_markup=_main_menu_keyboard(settings),
            parse_mode="HTML",
        )

    @router.message(Command("orders"))
    async def cmd_orders(message: Message) -> None:
        orders = db.list_user_orders(message.from_user.id, limit=8)
        if not orders:
            await message.answer("📦 Abhi aapka koi order nahi hai. Naya order karne ke liye /start dabayein.")
            return
        lines = ["📦 <b>Your Recent Orders:</b>\n"]
        for o in orders:
            status_label = "approved (verified)" if o.status == "verified" else o.status
            lines.append(
                f"• <code>{o.order_id}</code> — {html.escape(o.product_name)} "
                f"({format_inr(o.amount)}) → <b>{html.escape(status_label)}</b>"
            )
        await message.answer("\n".join(lines), parse_mode="HTML")

    @router.message(Command("help"))
    async def cmd_help(message: Message) -> None:
        await message.answer(_build_user_help_text(), parse_mode="HTML")

    @router.message(Command("commands"))
    async def cmd_commands(message: Message) -> None:
        if message.from_user and message.from_user.id in settings.admin_ids:
            await message.answer(_build_admin_command_sheet_text(), parse_mode="HTML")
        else:
            await message.answer(_build_user_help_text(), parse_mode="HTML")

    @router.callback_query(F.data == "back_menu")
    async def cb_back_menu(callback: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await callback.message.answer(
            f"🏠 <b>{html.escape(settings.store_name)} — Main Menu</b>\nApna option chunein:",
            reply_markup=_main_menu_keyboard(settings),
            parse_mode="HTML",
        )
        await callback.answer()

    @router.callback_query(F.data == "my_orders")
    async def cb_my_orders(callback: CallbackQuery) -> None:
        orders = db.list_user_orders(callback.from_user.id, limit=8)
        if not orders:
            await callback.answer("Abhi aapka koi order nahi hai.", show_alert=True)
            return
        lines = ["📦 <b>Your Recent Orders:</b>\n"]
        for o in orders:
            status_label = "approved (verified)" if o.status == "verified" else o.status
            lines.append(
                f"• <code>{o.order_id}</code> — {html.escape(o.product_name)} "
                f"({format_inr(o.amount)}) → <b>{html.escape(status_label)}</b>"
            )
        await callback.message.answer("\n".join(lines), parse_mode="HTML")
        await callback.answer()

    @router.callback_query(F.data.startswith("buy:"))
    async def cb_buy_product(callback: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        product_id = callback.data.split(":", 1)[1]
        product = get_product(product_id, settings.products_path)
        if not product:
            await callback.answer("Yeh option abhi available nahi hai.", show_alert=True)
            return

        if not settings.qr_image_path.exists():
            await callback.answer("QR image missing on server. Contact admin.", show_alert=True)
            return

        user = callback.from_user
        order = db.create_order(
            user_id=user.id,
            username=user.username,
            full_name=user.full_name,
            product_id=product.id,
            product_name=product.name,
            amount=product.price,
        )

        caption = (
            f"🧾 <b>Order Created:</b> <code>{order.order_id}</code>\n"
            f"🛒 <b>Option:</b> {html.escape(product.name)}\n"
            f"💵 <b>Exact Amount to Pay:</b> <b>{format_inr(product.price)}</b>\n"
        )
        if product.description:
            caption += f"ℹ️ {html.escape(product.description)}\n"

        caption += (
            "\n📲 <b>Steps:</b>\n"
            "1. Upar diya gaya QR kisi bhi UPI app (GPay / PhonePe / Paytm / Navi) se scan karein.\n"
            f"2. Exact <b>{format_inr(product.price)}</b> pay karein.\n"
            "3. Payment hone ke baad neeche <b>\"✅ I Have Paid (Submit UTR)\"</b> button dabayein."
        )

        await callback.message.answer_photo(
            photo=FSInputFile(settings.qr_image_path),
            caption=caption,
            reply_markup=_payment_keyboard(order.order_id),
            parse_mode="HTML",
        )
        await callback.answer()

    @router.callback_query(F.data.startswith("cancel:"))
    async def cb_cancel_order(callback: CallbackQuery, state: FSMContext) -> None:
        order_id = callback.data.split(":", 1)[1]
        await state.clear()
        cancelled = db.cancel_order(order_id, callback.from_user.id)
        if cancelled:
            await callback.message.answer(
                f"❌ Order <code>{html.escape(order_id)}</code> cancel kar diya gaya.",
                reply_markup=_main_menu_keyboard(settings),
                parse_mode="HTML",
            )
            await callback.answer("Order cancelled")
        else:
            await callback.answer("Order pehle hi submit/verify/cancel ho chuka hai.", show_alert=True)

    @router.callback_query(F.data.startswith("paid:"))
    async def cb_paid(callback: CallbackQuery, state: FSMContext) -> None:
        order_id = callback.data.split(":", 1)[1]
        order = db.get_order(order_id)
        if not order or order.user_id != callback.from_user.id:
            await callback.answer("Order nahi mila.", show_alert=True)
            return
        if order.status == "verified":
            await callback.answer("Yeh order pehle hi verify ho chuka hai!", show_alert=True)
            return
        if order.status == "cancelled":
            await callback.answer("Yeh order cancel ho chuka hai. Naya order banayein.", show_alert=True)
            return

        await state.set_state(PaymentStates.waiting_for_proof)
        await state.update_data(order_id=order_id)
        await callback.message.answer(
            (
                f"🔢 Order <code>{order.order_id}</code> (<b>{format_inr(order.amount)}</b>) ke liye "
                "apna <b>12-digit UTR / UPI Reference Number</b> bhejein.\n\n"
                "💡 <i>Chahein to aap payment ka Screenshot bhi bhej sakte hain (caption me UTR likh kar).</i>"
            ),
            parse_mode="HTML",
        )
        await callback.answer()

    # ---------------- Admin Commands & Callbacks ----------------

    @router.message(Command("admin"), F.from_user.id.in_(settings.admin_ids))
    async def cmd_admin(message: Message, state: FSMContext) -> None:
        await state.clear()
        text, maint_on = _build_admin_panel_text()
        await message.answer(text, reply_markup=_admin_panel_keyboard(maint_on), parse_mode="HTML")

    @router.callback_query(F.data == "adm_panel", F.from_user.id.in_(settings.admin_ids))
    async def cb_admin_panel(callback: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        text, maint_on = _build_admin_panel_text()
        await callback.message.answer(text, reply_markup=_admin_panel_keyboard(maint_on), parse_mode="HTML")
        await callback.answer()

    @router.callback_query(F.data == "adm_commands", F.from_user.id.in_(settings.admin_ids))
    async def cb_admin_commands(callback: CallbackQuery) -> None:
        await callback.message.answer(_build_admin_command_sheet_text(), parse_mode="HTML")
        await callback.answer()

    @router.message(Command("products"), F.from_user.id.in_(settings.admin_ids))
    async def cmd_products(message: Message) -> None:
        products = load_products(settings.products_path)
        lines = ["📋 <b>Active Products (products.json):</b>\n"]
        for p in products:
            lines.append(
                f"• <b>{html.escape(p.name)}</b> (<code>{html.escape(p.id)}</code>) "
                f"— {format_inr(p.price)} [{html.escape(p.delivery_type)}]"
            )
        await message.answer("\n".join(lines), parse_mode="HTML")

    @router.callback_query(F.data == "adm_products", F.from_user.id.in_(settings.admin_ids))
    async def cb_admin_products(callback: CallbackQuery) -> None:
        products = load_products(settings.products_path)
        lines = ["📋 <b>Active Products (products.json):</b>\n"]
        for p in products:
            lines.append(
                f"• <b>{html.escape(p.name)}</b> (<code>{html.escape(p.id)}</code>) "
                f"— {format_inr(p.price)} [{html.escape(p.delivery_type)}]"
            )
        await callback.message.answer("\n".join(lines), parse_mode="HTML")
        await callback.answer()

    @router.message(Command("approved"), F.from_user.id.in_(settings.admin_ids))
    async def cmd_approved(message: Message) -> None:
        await message.answer(_build_approved_orders_text(limit=15), parse_mode="HTML")

    @router.callback_query(F.data == "adm_approved", F.from_user.id.in_(settings.admin_ids))
    async def cb_admin_approved(callback: CallbackQuery) -> None:
        await callback.message.answer(_build_approved_orders_text(limit=15), parse_mode="HTML")
        await callback.answer()

    @router.message(Command("approve"), F.from_user.id.in_(settings.admin_ids))
    async def cmd_approve_order(message: Message, bot: Bot) -> None:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.answer("Usage: <code>/approve ORD-XXXXXX</code>", parse_mode="HTML")
            return
        order_id = parts[1].strip().upper()
        order = db.admin_decide_order(order_id, message.from_user.id, approve=True)
        if not order:
            await message.answer(
                f"⚠️ Order <code>{html.escape(order_id)}</code> pehle hi approved hai ya nahi mila.",
                parse_mode="HTML",
            )
            return
        await deliver_order(bot, settings, order, "Approved via /approve")
        await message.answer(f"✅ Order <code>{order.order_id}</code> approved!", parse_mode="HTML")

    @router.message(Command("send"), F.from_user.id.in_(settings.admin_ids))
    async def cmd_send(message: Message, state: FSMContext) -> None:
        await state.clear()
        parts = (message.text or "").split(maxsplit=1)
        preselected = _parse_order_ids(parts[1]) if len(parts) > 1 else []
        await state.set_state(AdminStates.waiting_for_send_file)
        await state.update_data(preselected_order_ids=preselected)
        extra = ""
        if preselected:
            extra = "\n\n🎯 <b>Selected Order ID(s):</b> " + ", ".join(
                f"<code>{html.escape(o)}</code>" for o in preselected
            )
        await message.answer(
            "📤 <b>Upload File / Delivery Content</b>\n\n"
            "Kripya woh <b>File</b> (Document, ZIP, APK, Lua, EXE, Photo, Video) ya <b>Text / Link</b> bhejein "
            "jo aap approved Order ID(s) ko send karna chahte hain.\n"
            "<i>(Cancel karne ke liye <code>/cancel</code> likhein.)</i>" + extra,
            parse_mode="HTML",
        )

    @router.callback_query(F.data == "adm_send", F.from_user.id.in_(settings.admin_ids))
    async def cb_admin_send(callback: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await state.set_state(AdminStates.waiting_for_send_file)
        await state.update_data(preselected_order_ids=[])
        await callback.message.answer(
            "📤 <b>Upload File / Delivery Content</b>\n\n"
            "Kripya woh <b>File</b> (Document, ZIP, APK, Lua, EXE, Photo, Video) ya <b>Text / Link</b> bhejein "
            "jo aap approved Order ID(s) ko send karna chahte hain.\n"
            "<i>(Cancel karne ke liye <code>/cancel</code> likhein.)</i>",
            parse_mode="HTML",
        )
        await callback.answer()

    @router.message(Command("maintenance"), F.from_user.id.in_(settings.admin_ids))
    async def cmd_maintenance(message: Message, state: FSMContext) -> None:
        await state.clear()
        raw = (message.text or "").strip()
        parts = raw.split(maxsplit=2)
        if len(parts) >= 2:
            sub = parts[1].lower()
            rest = parts[2].strip() if len(parts) > 2 else None
            if sub in ("on", "enable", "1", "true"):
                db.set_maintenance(True, rest)
                text, enabled = _build_maintenance_text()
                await message.answer("🔴 Maintenance mode <b>ON</b> kar diya gaya.\n\n" + text, reply_markup=_maintenance_keyboard(enabled), parse_mode="HTML")
                return
            if sub in ("off", "disable", "0", "false"):
                db.set_maintenance(False)
                text, enabled = _build_maintenance_text()
                await message.answer("🟢 Maintenance mode <b>OFF</b> kar diya gaya.\n\n" + text, reply_markup=_maintenance_keyboard(enabled), parse_mode="HTML")
                return
            if sub in ("msg", "message", "set") and rest:
                db.set_maintenance(db.is_maintenance_enabled(), rest)
                text, enabled = _build_maintenance_text()
                await message.answer("✅ Maintenance message update ho gaya.\n\n" + text, reply_markup=_maintenance_keyboard(enabled), parse_mode="HTML")
                return

        text, enabled = _build_maintenance_text()
        await message.answer(text, reply_markup=_maintenance_keyboard(enabled), parse_mode="HTML")

    @router.callback_query(F.data == "adm_maint_menu", F.from_user.id.in_(settings.admin_ids))
    async def cb_maint_menu(callback: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        text, enabled = _build_maintenance_text()
        await callback.message.answer(text, reply_markup=_maintenance_keyboard(enabled), parse_mode="HTML")
        await callback.answer()

    @router.callback_query(F.data == "adm_maint_toggle", F.from_user.id.in_(settings.admin_ids))
    async def cb_maint_toggle(callback: CallbackQuery) -> None:
        new_state = not db.is_maintenance_enabled()
        db.set_maintenance(new_state)
        text, enabled = _build_maintenance_text()
        try:
            await callback.message.edit_text(text, reply_markup=_maintenance_keyboard(enabled), parse_mode="HTML")
        except Exception:
            await callback.message.answer(text, reply_markup=_maintenance_keyboard(enabled), parse_mode="HTML")
        await callback.answer(f"Maintenance {'ON' if enabled else 'OFF'}")

    @router.callback_query(F.data == "adm_maint_edit_msg", F.from_user.id.in_(settings.admin_ids))
    async def cb_maint_edit_msg(callback: CallbackQuery, state: FSMContext) -> None:
        await state.set_state(AdminStates.waiting_for_maintenance_msg)
        await callback.message.answer(
            "✏️ Naya <b>Server Maintenance Message</b> likh kar bhejein "
            "(ya cancel karne ke liye <code>/cancel</code> likhein):",
            parse_mode="HTML",
        )
        await callback.answer()

    @router.message(Command("addtx"), F.from_user.id.in_(settings.admin_ids))
    async def cmd_addtx(message: Message, bot: Bot) -> None:
        parts = (message.text or "").split()
        if len(parts) < 3:
            await message.answer("Usage: <code>/addtx 299 412345678901</code>", parse_mode="HTML")
            return
        try:
            amount = float(parts[1].replace(",", ""))
        except ValueError:
            await message.answer("Invalid amount. Example: <code>/addtx 299 412345678901</code>", parse_mode="HTML")
            return
        utr = normalize_utr(parts[2])
        if not utr:
            await message.answer("Invalid UTR (10-22 alphanumeric/digits required).")
            return

        tx, created = db.record_bank_transaction(
            utr=utr,
            amount=amount,
            source=f"admin:{message.from_user.id}",
            raw_text=f"Manual admin entry {amount} {utr}",
        )
        matched = db.try_auto_verify_by_utr(tx.utr)
        if matched:
            await deliver_order(bot, settings, matched, "Verified via Admin /addtx")
            await message.answer(
                f"✅ Transaction logged &amp; matched order <code>{matched.order_id}</code>!",
                parse_mode="HTML",
            )
        else:
            status_note = "Logged new" if created else "Already existed"
            await message.answer(
                f"✅ {status_note} tx: <b>{format_inr(tx.amount)}</b> | UTR: <code>{tx.utr}</code>\n"
                "Ab jab user yeh UTR dalega, order auto-verify ho jayega.",
                parse_mode="HTML",
            )

    @router.callback_query(F.data.startswith("adm_ok:"), F.from_user.id.in_(settings.admin_ids))
    async def cb_admin_approve(callback: CallbackQuery, bot: Bot) -> None:
        order_id = callback.data.split(":", 1)[1]
        order = db.admin_decide_order(order_id, callback.from_user.id, approve=True)
        if not order:
            await callback.answer("Order pehle hi verify ho chuka hai ya nahi mila.", show_alert=True)
            return

        await deliver_order(bot, settings, order, "Approved by Admin")
        await callback.answer("Approved!")
        try:
            if callback.message.caption is not None:
                await callback.message.edit_caption(
                    caption=callback.message.caption + "\n\n✅ <b>APPROVED BY ADMIN</b>",
                    parse_mode="HTML",
                )
            else:
                await callback.message.edit_text(
                    text=callback.message.text + "\n\n✅ <b>APPROVED BY ADMIN</b>",
                    parse_mode="HTML",
                )
        except Exception:
            pass

    @router.callback_query(F.data.startswith("adm_no:"), F.from_user.id.in_(settings.admin_ids))
    async def cb_admin_reject(callback: CallbackQuery, bot: Bot) -> None:
        order_id = callback.data.split(":", 1)[1]
        order = db.admin_decide_order(order_id, callback.from_user.id, approve=False)
        if not order:
            await callback.answer("Order update nahi ho saka.", show_alert=True)
            return

        try:
            await bot.send_message(
                chat_id=order.user_id,
                text=(
                    f"❌ Order <code>{order.order_id}</code> ka payment verify nahi ho paya.\n"
                    "Agar paise kate hain to sahi UTR ke saath naya order banayein ya Admin se sampark karein."
                ),
                parse_mode="HTML",
            )
        except Exception:
            logger.warning("Could not notify user %s of rejection", order.user_id)

        await callback.answer("Order rejected.")
        try:
            if callback.message.caption is not None:
                await callback.message.edit_caption(
                    caption=callback.message.caption + "\n\n❌ <b>REJECTED BY ADMIN</b>",
                    parse_mode="HTML",
                )
            else:
                await callback.message.edit_text(
                    text=callback.message.text + "\n\n❌ <b>REJECTED BY ADMIN</b>",
                    parse_mode="HTML",
                )
        except Exception:
            pass

    # ---------------- FSM State Handlers ----------------

    @router.message(AdminStates.waiting_for_maintenance_msg, F.from_user.id.in_(settings.admin_ids))
    async def handle_maintenance_message_input(message: Message, state: FSMContext) -> None:
        if not message.text or not message.text.strip():
            await message.answer("Kripya text message bhejein (ya <code>/cancel</code> karein).", parse_mode="HTML")
            return
        db.set_maintenance(db.is_maintenance_enabled(), message.text.strip())
        await state.clear()
        text, enabled = _build_maintenance_text()
        await message.answer(
            "✅ Maintenance message save ho gaya!\n\n" + text,
            reply_markup=_maintenance_keyboard(enabled),
            parse_mode="HTML",
        )

    @router.message(AdminStates.waiting_for_send_file, F.from_user.id.in_(settings.admin_ids))
    async def handle_admin_send_file(message: Message, state: FSMContext, bot: Bot) -> None:
        media_type: Optional[str] = None
        file_id: Optional[str] = None
        file_name: Optional[str] = None
        text_content: Optional[str] = message.caption

        if message.document:
            media_type = "document"
            file_id = message.document.file_id
            file_name = message.document.file_name or "file"
        elif message.photo:
            media_type = "photo"
            file_id = message.photo[-1].file_id
            file_name = "photo.jpg"
        elif message.video:
            media_type = "video"
            file_id = message.video.file_id
            file_name = message.video.file_name or "video.mp4"
        elif message.audio:
            media_type = "audio"
            file_id = message.audio.file_id
            file_name = message.audio.file_name or "audio"
        elif message.text and message.text.strip():
            media_type = "text"
            text_content = message.text.strip()
            file_name = "text/link"
        else:
            await message.answer(
                "⚠️ Unsupported message type. Kripya Document, Photo, Video, Audio, ya Text/Link bhejein "
                "(ya <code>/cancel</code> karein).",
                parse_mode="HTML",
            )
            return

        data = await state.get_data()
        preselected: List[str] = data.get("preselected_order_ids") or []
        if preselected:
            summary = await _deliver_payload_to_order_ids(
                bot=bot,
                admin_id=message.from_user.id,
                order_ids=preselected,
                media_type=media_type,
                file_id=file_id,
                file_name=file_name,
                text_content=text_content,
            )
            await state.clear()
            await message.answer(summary, parse_mode="HTML")
            return

        await state.update_data(
            media_type=media_type,
            file_id=file_id,
            file_name=file_name,
            text_content=text_content,
        )
        await state.set_state(AdminStates.waiting_for_send_order_ids)

        approved = db.list_approved_orders(limit=8)
        recent_block = ""
        if approved:
            lines = ["\n\n<b>Recent Approved Orders (tap to copy):</b>"]
            for o, deliv_count in approved:
                user_tag = f"@{html.escape(o.username)}" if o.username else html.escape(o.full_name)
                badge = f"✅ {deliv_count}x" if deliv_count > 0 else "⏳ Pending"
                lines.append(f"• <code>{o.order_id}</code> — {html.escape(o.product_name)} | {user_tag} | {badge}")
            recent_block = "\n".join(lines)

        await message.answer(
            f"✅ <b>Ready to Send:</b> <code>{html.escape(file_name or media_type)}</code>\n\n"
            "Ab woh <b>Order ID(s)</b> daalein jinko yeh bhejna hai:\n"
            "• Single: <code>ORD-A1B2C3</code>\n"
            "• Multiple (space, comma ya new line se): <code>ORD-A1B2C3 ORD-D4E5F6</code>\n\n"
            "⚠️ <i>Sirf <b>Approved (Verified)</b> Order IDs ko hi file jayegi.</i>"
            + recent_block,
            parse_mode="HTML",
        )

    @router.message(AdminStates.waiting_for_send_order_ids, F.from_user.id.in_(settings.admin_ids))
    async def handle_admin_send_order_ids(message: Message, state: FSMContext, bot: Bot) -> None:
        if not message.text or not message.text.strip():
            await message.answer(
                "Kripya ek ya multiple Order IDs text me daalein (e.g. <code>ORD-A1B2C3 ORD-D4E5F6</code>) "
                "ya <code>/cancel</code> karein.",
                parse_mode="HTML",
            )
            return

        order_ids = _parse_order_ids(message.text)
        if not order_ids:
            await message.answer("Koi valid Order ID nahi mila. Dubara try karein ya <code>/cancel</code> likhein.", parse_mode="HTML")
            return

        data = await state.get_data()
        summary = await _deliver_payload_to_order_ids(
            bot=bot,
            admin_id=message.from_user.id,
            order_ids=order_ids,
            media_type=data["media_type"],
            file_id=data.get("file_id"),
            file_name=data.get("file_name"),
            text_content=data.get("text_content"),
        )
        await state.clear()
        await message.answer(summary, parse_mode="HTML")

    @router.message(PaymentStates.waiting_for_proof)
    async def handle_payment_proof(message: Message, state: FSMContext, bot: Bot) -> None:
        data = await state.get_data()
        order_id = data.get("order_id")
        order = db.get_order(order_id) if order_id else None

        if not order or order.user_id != message.from_user.id:
            await state.clear()
            await message.answer("Session expire ho gaya. /start se dubara try karein.")
            return

        if order.status == "verified":
            await state.clear()
            await message.answer(f"✅ Order <code>{order.order_id}</code> pehle hi verify ho chuka hai!", parse_mode="HTML")
            return

        screenshot_file_id: Optional[str] = None
        raw_utr_input: Optional[str] = None

        if message.photo:
            screenshot_file_id = message.photo[-1].file_id
            raw_utr_input = message.caption
        elif message.text:
            raw_utr_input = message.text
        else:
            await message.answer("Kripya apna 12-digit UTR number text me bhejein ya payment screenshot bhejein.")
            return

        utr: Optional[str] = extract_user_utr(raw_utr_input) if raw_utr_input else None

        if not message.photo and not utr:
            await message.answer(
                "⚠️ Valid UTR / Reference Number nahi mila.\n"
                "Apne UPI app ki payment history me <b>12-digit UTR / UPI Ref No.</b> dekhein "
                "(jaise <code>412345678901</code>) aur wahi bhejein:",
                parse_mode="HTML",
            )
            return

        if utr and db.is_utr_used_by_other_order(utr, order.order_id):
            await message.answer(
                f"⛔ UTR <code>{html.escape(utr)}</code> kisi aur order me pehle hi use ho chuka hai. "
                "Agar galti hui hai to sahi UTR bhejein ya Admin se sampark karein.",
                parse_mode="HTML",
            )
            return

        updated_order = db.update_order_submission(
            order_id=order.order_id,
            utr=utr,
            screenshot_file_id=screenshot_file_id,
            status="pending_verification",
        )
        await state.clear()

        if utr:
            ok, reason, verified_order = db.try_auto_verify_order(order.order_id, utr)
            if ok and verified_order:
                await deliver_order(bot, settings, verified_order, "Auto-Verified via Bank Webhook")
                return
            if reason == "amount_mismatch":
                await message.answer(
                    (
                        f"⚠️ UTR <code>{html.escape(utr)}</code> mila, lekin receive hua amount order ke "
                        f"<b>{format_inr(order.amount)}</b> se kam hai.\n"
                        "Admin ko notify kar diya gaya hai."
                    ),
                    parse_mode="HTML",
                )
                await _send_admin_review(bot, updated_order, "Amount mismatch detected in webhook tx")
                return

        await message.answer(
            (
                f"⏳ <b>Verification Pending!</b>\n"
                f"• <b>Order:</b> <code>{order.order_id}</code>\n"
                f"• <b>UTR:</b> <code>{html.escape(utr or 'Screenshot only')}</code>\n\n"
                "Jaise hi bank SMS/notification webhook match hota hai, aapko turant update mil jayega "
                "(ya Admin manually approve kar denge)."
            ),
            parse_mode="HTML",
        )
        note = "Waiting for bank SMS webhook match (or manual approve)" if utr else "Screenshot submitted without UTR"
        await _send_admin_review(bot, updated_order, note)

    return router

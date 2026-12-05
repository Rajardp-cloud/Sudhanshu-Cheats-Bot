from __future__ import annotations

import logging
from typing import Optional

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from config import Settings, format_inr, get_product, load_products
from db import Database, Order
from delivery import deliver_order
from parser import extract_user_utr, normalize_utr

logger = logging.getLogger(__name__)


class PaymentStates(StatesGroup):
    waiting_for_proof = State()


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


def create_router(settings: Settings, db: Database) -> Router:
    router = Router()

    async def _send_admin_review(bot: Bot, order: Order, note: str) -> None:
        user_tag = f"@{order.username}" if order.username else order.full_name
        caption = (
            f"🔔 <b>Payment Verification Needed</b>\n"
            f"• <b>Order:</b> <code>{order.order_id}</code>\n"
            f"• <b>User:</b> {user_tag} (<code>{order.user_id}</code>)\n"
            f"• <b>Product:</b> {order.product_name}\n"
            f"• <b>Amount:</b> {format_inr(order.amount)}\n"
            f"• <b>UTR:</b> <code>{order.utr or 'Not provided'}</code>\n"
            f"• <b>Note:</b> {note}"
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

    @router.message(CommandStart())
    async def cmd_start(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer(
            (
                f"👋 Welcome to <b>{settings.store_name}</b>!\n\n"
                "Neeche diye gaye options me se apna package chunein. "
                "Har option par aapko payment QR milega, aur payment ke baad UTR daalne par verification hoga:"
            ),
            reply_markup=_main_menu_keyboard(settings),
            parse_mode="HTML",
        )

    @router.callback_query(F.data == "back_menu")
    async def cb_back_menu(callback: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await callback.message.answer(
            f"🏠 <b>{settings.store_name} — Main Menu</b>\nApna option chunein:",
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
            lines.append(
                f"• <code>{o.order_id}</code> — {o.product_name} ({format_inr(o.amount)}) → <b>{o.status}</b>"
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
            f"🛒 <b>Option:</b> {product.name}\n"
            f"💵 <b>Exact Amount to Pay:</b> <b>{format_inr(product.price)}</b>\n"
        )
        if product.description:
            caption += f"ℹ️ {product.description}\n"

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
                f"❌ Order <code>{order_id}</code> cancel kar diya gaya.",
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
                f"🔢 Order <code>{order_id}</code> (<b>{format_inr(order.amount)}</b>) ke liye "
                "apna <b>12-digit UTR / UPI Reference Number</b> bhejein.\n\n"
                "💡 <i>Chahein to aap payment ka Screenshot bhi bhej sakte hain (caption me UTR likh kar).</i>"
            ),
            parse_mode="HTML",
        )
        await callback.answer()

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
                f"⛔ UTR <code>{utr}</code> kisi aur order me pehle hi use ho chuka hai. "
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
                        f"⚠️ UTR <code>{utr}</code> mila, lekin receive hua amount order ke "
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
                f"• <b>UTR:</b> <code>{utr or 'Screenshot only'}</code>\n\n"
                "Jaise hi bank SMS/notification webhook match hota hai, aapko turant auto-delivery mil jayegi "
                "(ya Admin manually approve kar denge)."
            ),
            parse_mode="HTML",
        )
        note = "Waiting for bank SMS webhook match (or manual approve)" if utr else "Screenshot submitted without UTR"
        await _send_admin_review(bot, updated_order, note)

    # ---------------- Admin Commands & Callbacks ----------------

    @router.message(Command("admin"), F.from_user.id.in_(settings.admin_ids))
    async def cmd_admin(message: Message) -> None:
        stats = db.get_stats()
        pending = db.list_pending_orders(limit=10)
        text = (
            f"🛠 <b>{settings.store_name} — Admin Panel</b>\n\n"
            f"• Total Orders: <b>{stats['total_orders']}</b>\n"
            f"• Verified Orders: <b>{stats['verified_orders']}</b>\n"
            f"• Pending Review: <b>{stats['pending_orders']}</b>\n"
            f"• Bank Tx Logged: <b>{stats['tx_count']}</b>\n"
            f"• Total Verified Revenue: <b>{format_inr(stats['revenue'])}</b>\n\n"
            "<b>Commands:</b>\n"
            "• <code>/addtx &lt;amount&gt; &lt;utr&gt;</code> — Bank tx manually log & auto-match karein\n"
            "• <code>/products</code> — Active products dekhein\n"
        )
        if pending:
            text += "\n<b>Pending / Awaiting Orders:</b>\n"
            for o in pending[:5]:
                text += f"• <code>{o.order_id}</code> | {o.product_name} ({format_inr(o.amount)}) | UTR: <code>{o.utr or '-'}</code> | {o.status}\n"
        await message.answer(text, parse_mode="HTML")

    @router.message(Command("products"), F.from_user.id.in_(settings.admin_ids))
    async def cmd_products(message: Message) -> None:
        products = load_products(settings.products_path)
        lines = ["📋 <b>Active Products (products.json):</b>\n"]
        for p in products:
            lines.append(f"• <b>{p.name}</b> (<code>{p.id}</code>) — {format_inr(p.price)} [{p.delivery_type}]")
        await message.answer("\n".join(lines), parse_mode="HTML")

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
                f"✅ Transaction logged & matched order <code>{matched.order_id}</code>!",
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
        await callback.answer("Approved & Delivered!")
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

    return router

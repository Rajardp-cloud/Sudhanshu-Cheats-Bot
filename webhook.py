from __future__ import annotations

import hmac
import json
import logging
from typing import Any, Dict, Optional

from aiohttp import web
from aiogram import Bot

from config import Settings, format_inr
from db import Database
from delivery import deliver_order
from parser import parse_payment_notification

logger = logging.getLogger(__name__)


def _extract_secret(request: web.Request, payload: Dict[str, Any]) -> str:
    header_secret = request.headers.get("X-Webhook-Secret", "").strip()
    if header_secret:
        return header_secret

    auth = request.headers.get("Authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()

    query_secret = request.query.get("secret", "").strip()
    if query_secret:
        return query_secret

    return str(payload.get("secret", "")).strip()


async def _parse_payload(request: web.Request) -> Dict[str, Any]:
    raw_body = await request.text()
    content_type = request.content_type.lower()

    if "json" in content_type or raw_body.lstrip().startswith("{"):
        try:
            data = json.loads(raw_body)
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            pass

    if "form" in content_type:
        post_data = await request.post()
        return {k: str(v) for k, v in post_data.items()}

    return {"text": raw_body}


def create_webhook_app(bot: Bot, db: Database, settings: Settings) -> web.Application:
    app = web.Application()

    async def health(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "status": "ok",
                "store": settings.store_name,
                "maintenance": db.is_maintenance_enabled(),
            }
        )

    async def handle_payment_webhook(request: web.Request) -> web.Response:
        payload = await _parse_payload(request)

        if settings.webhook_secret:
            provided = _extract_secret(request, payload)
            if not provided or not hmac.compare_digest(provided, settings.webhook_secret):
                logger.warning("Unauthorized webhook request from %s", request.remote)
                return web.json_response({"ok": False, "error": "unauthorized"}, status=401)

        text_parts = [
            str(payload.get("title", "")),
            str(payload.get("text", "")),
            str(payload.get("message", "")),
            str(payload.get("body", "")),
            str(payload.get("content", "")),
        ]
        raw_text = " ".join(part.strip() for part in text_parts if part and part.strip()).strip()
        source = str(payload.get("source") or payload.get("app") or "phone_forwarder").strip()

        explicit_amount: Optional[float] = None
        if payload.get("amount") not in (None, ""):
            try:
                explicit_amount = float(str(payload["amount"]).replace(",", "").strip())
            except ValueError:
                explicit_amount = None

        explicit_utr: Optional[str] = None
        for key in ("utr", "rrn", "ref", "txn_id", "transaction_id"):
            val = payload.get(key)
            if val not in (None, ""):
                explicit_utr = str(val).strip()
                break

        parsed = parse_payment_notification(
            raw_text=raw_text,
            explicit_amount=explicit_amount,
            explicit_utr=explicit_utr,
        )
        if not parsed:
            logger.info("Ignored non-credit or unparseable notification from %s: %r", source, raw_text)
            return web.json_response(
                {"ok": False, "ignored": True, "reason": "no_credit_amount_or_utr"},
                status=200,
            )

        tx, created = db.record_bank_transaction(
            utr=parsed.utr,
            amount=parsed.amount,
            source=source,
            raw_text=raw_text or f"explicit amount={parsed.amount} utr={parsed.utr}",
        )

        matched_order = db.try_auto_verify_by_utr(tx.utr)
        if matched_order:
            await deliver_order(bot, settings, matched_order, "Auto-Verified via Bank Webhook")
            return web.json_response(
                {
                    "ok": True,
                    "utr": tx.utr,
                    "amount": tx.amount,
                    "matched_order_id": matched_order.order_id,
                    "auto_delivered": True,
                }
            )

        if created:
            for admin_id in settings.admin_ids:
                try:
                    await bot.send_message(
                        chat_id=admin_id,
                        text=(
                            f"🏦 <b>Bank Payment Received</b>\n"
                            f"• <b>Amount:</b> {format_inr(tx.amount)}\n"
                            f"• <b>UTR:</b> <code>{tx.utr}</code>\n"
                            f"• <b>Source:</b> {tx.source}\n"
                            f"• <i>Waiting for user to submit this UTR in bot.</i>"
                        ),
                        parse_mode="HTML",
                    )
                except Exception:
                    logger.warning("Failed to notify admin %s of incoming tx", admin_id, exc_info=True)

        return web.json_response(
            {
                "ok": True,
                "created": created,
                "utr": tx.utr,
                "amount": tx.amount,
                "matched_order_id": tx.matched_order_id,
                "auto_delivered": False,
            }
        )

    app.router.add_get("/health", health)
    app.router.add_post("/webhook/payment", handle_payment_webhook)
    return app

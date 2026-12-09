from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp.test_utils import AioHTTPTestCase
from aiogram.types import Message

from bot import MaintenanceMiddleware, _parse_order_ids
from config import BASE_DIR, Settings, load_products
from db import Database
from delivery import deliver_order, send_admin_payload_to_order
from parser import extract_user_utr, parse_payment_notification
from webhook import create_webhook_app


class ParserTests(unittest.TestCase):
    def test_parse_indian_bank_credit_sms(self) -> None:
        sms = "Dear User, your A/c X1234 is credited by Rs.299.00 on 05-12-26 via UPI Ref No 412345678901."
        parsed = parse_payment_notification(sms)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.amount, 299.0)
        self.assertEqual(parsed.utr, "412345678901")

    def test_parse_upi_app_notification(self) -> None:
        notif = "You received ₹1,999 from Rahul Sharma. UPI Ref: 509876543210"
        parsed = parse_payment_notification(notif)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.amount, 1999.0)
        self.assertEqual(parsed.utr, "509876543210")

    def test_ignore_debit_sms(self) -> None:
        sms = "Rs.500.00 debited from A/c X1234 to UPI/987654321012"
        parsed = parse_payment_notification(sms)
        self.assertIsNone(parsed)

    def test_extract_user_utr(self) -> None:
        self.assertEqual(extract_user_utr("4123 4567 8901"), "412345678901")
        self.assertEqual(extract_user_utr("my utr is 412345678901"), "412345678901")
        self.assertIsNone(extract_user_utr("done bro"))


class DatabaseMatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_webhook_before_user_utr_and_replay_protection(self) -> None:
        self.db.record_bank_transaction("412345678901", 299.0, "sms", "Rs.299 credited UTR 412345678901")
        order1 = self.db.create_order(111, "user1", "User One", "mod_apk", "Mod APK", 299.0)
        ok, status, verified = self.db.try_auto_verify_order(order1.order_id, "412345678901")
        self.assertTrue(ok)
        self.assertEqual(status, "verified")
        self.assertIsNotNone(verified)

        # Replay with same UTR must fail
        order2 = self.db.create_order(222, "user2", "User Two", "mod_apk", "Mod APK", 299.0)
        ok2, status2, _ = self.db.try_auto_verify_order(order2.order_id, "412345678901")
        self.assertFalse(ok2)
        self.assertEqual(status2, "utr_already_claimed")

    def test_underpayment_rejected(self) -> None:
        self.db.record_bank_transaction("509876543210", 299.0, "sms", "Rs.299 credited UTR 509876543210")
        order = self.db.create_order(111, "user1", "User One", "course", "Course", 1999.0)
        ok, status, _ = self.db.try_auto_verify_order(order.order_id, "509876543210")
        self.assertFalse(ok)
        self.assertEqual(status, "amount_mismatch")

    def test_maintenance_settings_persistence(self) -> None:
        self.assertFalse(self.db.is_maintenance_enabled())
        self.db.set_maintenance(True, "Server upgrade chal raha hai, 10 min wait karein.")
        self.assertTrue(self.db.is_maintenance_enabled())
        self.assertEqual(self.db.get_maintenance_message(), "Server upgrade chal raha hai, 10 min wait karein.")
        self.db.set_maintenance(False)
        self.assertFalse(self.db.is_maintenance_enabled())
        # Custom message remains saved across toggle off
        self.assertEqual(self.db.get_maintenance_message(), "Server upgrade chal raha hai, 10 min wait karein.")

    def test_approved_orders_and_delivery_tracking(self) -> None:
        o1 = self.db.create_order(111, "u1", "User 1", "loader_1m", "Loader (1 Month)", 199.0)
        o2 = self.db.create_order(222, "u2", "User 2", "lua_pack_1m", "Lua Pack File (1 Month)", 99.0)
        self.db.admin_decide_order(o1.order_id, 8019556777, approve=True)

        approved = self.db.list_approved_orders()
        self.assertEqual(len(approved), 1)
        self.assertEqual(approved[0][0].order_id, o1.order_id)
        self.assertEqual(approved[0][1], 0)

        self.db.record_order_delivery(o1.order_id, 8019556777, "document", file_id="file123", file_name="loader.zip")
        approved_after = self.db.list_approved_orders()
        self.assertEqual(approved_after[0][1], 1)
        self.assertEqual(self.db.get_order(o2.order_id).status, "awaiting_payment")


class CatalogAndHelperTests(unittest.TestCase):
    def test_products_catalog_order_and_prices(self) -> None:
        products = load_products(BASE_DIR / "products.json")
        ids = [p.id for p in products]
        self.assertEqual(ids, ["mod_apk", "course", "loader_1m", "lua_pack_1m"])
        by_id = {p.id: p for p in products}
        self.assertEqual(by_id["course"].price, 1999.0)
        self.assertEqual(by_id["loader_1m"].price, 199.0)
        self.assertEqual(by_id["loader_1m"].delivery_type, "manual")
        self.assertEqual(by_id["lua_pack_1m"].price, 99.0)
        self.assertEqual(by_id["lua_pack_1m"].delivery_type, "manual")

    def test_parse_order_ids_single_and_multiple(self) -> None:
        parsed = _parse_order_ids("ord-aaa111, ORD-BBB222\nORD-AAA111; ord-ccc333")
        self.assertEqual(parsed, ["ORD-AAA111", "ORD-BBB222", "ORD-CCC333"])


class AsyncFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        tmp_dir = Path(self.tmp.name)
        self.products_path = tmp_dir / "products.json"
        self.products_path.write_text(
            '[{"id":"loader_1m","name":"Loader (1 Month)","price":199,"description":"d","delivery_type":"manual","delivery_content":"","active":true}]',
            encoding="utf-8",
        )
        self.db = Database(tmp_dir / "test.db")
        self.settings = Settings(
            bot_token="123:ABC",
            admin_ids={8019556777},
            qr_image_path=tmp_dir / "qr.jpg",
            webhook_host="127.0.0.1",
            webhook_port=8080,
            webhook_secret="mysecret",
            db_path=tmp_dir / "test.db",
            store_name="Test Store",
            products_path=self.products_path,
        )
        self.mock_bot = AsyncMock()

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    async def test_manual_delivery_product_approval_and_admin_payload(self) -> None:
        order = self.db.create_order(555, "buyer", "Buyer", "loader_1m", "Loader (1 Month)", 199.0)
        approved = self.db.admin_decide_order(order.order_id, 8019556777, approve=True)
        await deliver_order(self.mock_bot, self.settings, approved, "Approved by Admin")

        # First call notifies buyer, second notifies admin with Order ID
        self.assertEqual(self.mock_bot.send_message.call_count, 2)
        buyer_call = self.mock_bot.send_message.call_args_list[0].kwargs
        self.assertEqual(buyer_call["chat_id"], 555)
        self.assertIn(order.order_id, buyer_call["text"])

        admin_call = self.mock_bot.send_message.call_args_list[1].kwargs
        self.assertEqual(admin_call["chat_id"], 8019556777)
        self.assertIn("/send", admin_call["text"])

        # Now admin sends uploaded document to approved order
        await send_admin_payload_to_order(
            self.mock_bot,
            approved,
            media_type="document",
            file_id="BQACAgUAAxkBAAI",
            text_content="Here is your Loader",
        )
        self.mock_bot.send_document.assert_called_once()
        doc_kwargs = self.mock_bot.send_document.call_args.kwargs
        self.assertEqual(doc_kwargs["chat_id"], 555)
        self.assertEqual(doc_kwargs["document"], "BQACAgUAAxkBAAI")
        self.assertIn(order.order_id, doc_kwargs["caption"])

    async def test_maintenance_middleware_blocks_users_allows_admins(self) -> None:
        self.db.set_maintenance(True, "Under maintenance till 9 PM")
        mw = MaintenanceMiddleware(self.settings, self.db)
        handler = AsyncMock(return_value="ok")

        user_msg = AsyncMock(spec=Message)
        user_msg.from_user = SimpleNamespace(id=123456)
        user_msg.answer = AsyncMock()
        res_user = await mw(handler, user_msg, {"event_from_user": user_msg.from_user})
        self.assertIsNone(res_user)
        handler.assert_not_called()
        user_msg.answer.assert_called_once()
        self.assertIn("Under maintenance till 9 PM", user_msg.answer.call_args.args[0])

        admin_msg = AsyncMock(spec=Message)
        admin_msg.from_user = SimpleNamespace(id=8019556777)
        res_admin = await mw(handler, admin_msg, {"event_from_user": admin_msg.from_user})
        self.assertEqual(res_admin, "ok")
        handler.assert_called_once()


class WebhookTests(AioHTTPTestCase):
    async def get_application(self):
        self.tmp = tempfile.TemporaryDirectory()
        tmp_dir = Path(self.tmp.name)
        products_path = tmp_dir / "products.json"
        products_path.write_text(
            '[{"id":"mod_apk","name":"Mod APK","price":299,"description":"d","delivery_type":"text","delivery_content":"Here is your link","active":true}]',
            encoding="utf-8",
        )
        self.db = Database(tmp_dir / "test.db")
        self.settings = Settings(
            bot_token="123:ABC",
            admin_ids={8019556777},
            qr_image_path=tmp_dir / "qr.jpg",
            webhook_host="127.0.0.1",
            webhook_port=8080,
            webhook_secret="mysecret",
            db_path=tmp_dir / "test.db",
            store_name="Test Store",
            products_path=products_path,
        )
        self.mock_bot = AsyncMock()
        return create_webhook_app(self.mock_bot, self.db, self.settings)

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        self.tmp.cleanup()

    async def test_webhook_rejects_bad_secret(self) -> None:
        resp = await self.client.post(
            "/webhook/payment",
            json={"text": "Rs.299 credited UTR 412345678901"},
            headers={"X-Webhook-Secret": "wrong"},
        )
        self.assertEqual(resp.status, 401)

    async def test_webhook_auto_verifies_waiting_order(self) -> None:
        order = self.db.create_order(999, "buyer", "Buyer", "mod_apk", "Mod APK", 299.0)
        self.db.update_order_submission(order.order_id, utr="412345678901")

        resp = await self.client.post(
            "/webhook/payment",
            json={"text": "Rs.299.00 credited to A/c via UPI Ref 412345678901"},
            headers={"X-Webhook-Secret": "mysecret"},
        )
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["auto_delivered"])
        self.assertEqual(body["matched_order_id"], order.order_id)
        updated = self.db.get_order(order.order_id)
        self.assertEqual(updated.status, "verified")
        self.mock_bot.send_message.assert_called()


if __name__ == "__main__":
    unittest.main()

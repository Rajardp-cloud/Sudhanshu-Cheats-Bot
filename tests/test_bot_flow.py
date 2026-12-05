from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from aiohttp.test_utils import AioHTTPTestCase

from config import Settings
from db import Database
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

from __future__ import annotations

from contextlib import contextmanager
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional


DEFAULT_MAINTENANCE_MESSAGE = (
    "🚧 Server abhi maintenance mein hai.\n"
    "Kripya thodi der baad dubara try karein. Issue resolve hote hi aapko update mil jayega."
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Order:
    order_id: str
    user_id: int
    username: Optional[str]
    full_name: str
    product_id: str
    product_name: str
    amount: float
    utr: Optional[str]
    screenshot_file_id: Optional[str]
    status: str
    verified_by: Optional[str]
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class BankTransaction:
    id: int
    utr: str
    amount: float
    source: str
    raw_text: str
    matched_order_id: Optional[str]
    received_at: str


class Database:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    username TEXT,
                    full_name TEXT NOT NULL,
                    product_id TEXT NOT NULL,
                    product_name TEXT NOT NULL,
                    amount REAL NOT NULL,
                    utr TEXT,
                    screenshot_file_id TEXT,
                    status TEXT NOT NULL,
                    verified_by TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id);
                CREATE INDEX IF NOT EXISTS idx_orders_utr ON orders(utr);
                CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);

                CREATE TABLE IF NOT EXISTS bank_transactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    utr TEXT UNIQUE NOT NULL,
                    amount REAL NOT NULL,
                    source TEXT NOT NULL,
                    raw_text TEXT NOT NULL,
                    matched_order_id TEXT,
                    received_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS order_deliveries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id TEXT NOT NULL,
                    admin_id INTEGER NOT NULL,
                    media_type TEXT NOT NULL,
                    file_id TEXT,
                    file_name TEXT,
                    text_content TEXT,
                    delivered_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_deliveries_order ON order_deliveries(order_id);

                CREATE TABLE IF NOT EXISTS bot_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )

    @staticmethod
    def _row_to_order(row: sqlite3.Row) -> Order:
        return Order(
            order_id=row["order_id"],
            user_id=row["user_id"],
            username=row["username"],
            full_name=row["full_name"],
            product_id=row["product_id"],
            product_name=row["product_name"],
            amount=float(row["amount"]),
            utr=row["utr"],
            screenshot_file_id=row["screenshot_file_id"],
            status=row["status"],
            verified_by=row["verified_by"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_tx(row: sqlite3.Row) -> BankTransaction:
        return BankTransaction(
            id=int(row["id"]),
            utr=row["utr"],
            amount=float(row["amount"]),
            source=row["source"],
            raw_text=row["raw_text"],
            matched_order_id=row["matched_order_id"],
            received_at=row["received_at"],
        )

    def create_order(
        self,
        user_id: int,
        username: Optional[str],
        full_name: str,
        product_id: str,
        product_name: str,
        amount: float,
    ) -> Order:
        now = _utc_now()
        with self._connect() as conn:
            order_id = f"ORD-{secrets.token_hex(3).upper()}"
            conn.execute(
                """
                INSERT INTO orders (
                    order_id, user_id, username, full_name,
                    product_id, product_name, amount, status,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'awaiting_payment', ?, ?)
                """,
                (order_id, user_id, username, full_name, product_id, product_name, amount, now, now),
            )
            row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            return self._row_to_order(row)

    def get_order(self, order_id: str) -> Optional[Order]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            return self._row_to_order(row) if row else None

    def list_user_orders(self, user_id: int, limit: int = 10) -> List[Order]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM orders WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
            return [self._row_to_order(r) for r in rows]

    def list_pending_orders(self, limit: int = 20) -> List[Order]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM orders
                WHERE status IN ('pending_verification', 'awaiting_payment')
                ORDER BY created_at DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [self._row_to_order(r) for r in rows]

    def is_utr_used_by_other_order(self, utr: str, exclude_order_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM orders
                WHERE utr = ? AND order_id != ? AND status IN ('verified', 'pending_verification')
                LIMIT 1
                """,
                (utr, exclude_order_id),
            ).fetchone()
            return row is not None

    def update_order_submission(
        self,
        order_id: str,
        utr: Optional[str] = None,
        screenshot_file_id: Optional[str] = None,
        status: str = "pending_verification",
    ) -> Optional[Order]:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE orders
                SET utr = COALESCE(?, utr),
                    screenshot_file_id = COALESCE(?, screenshot_file_id),
                    status = ?,
                    updated_at = ?
                WHERE order_id = ?
                """,
                (utr, screenshot_file_id, status, now, order_id),
            )
            row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            return self._row_to_order(row) if row else None

    def cancel_order(self, order_id: str, user_id: int) -> bool:
        now = _utc_now()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE orders
                SET status = 'cancelled', updated_at = ?
                WHERE order_id = ? AND user_id = ? AND status = 'awaiting_payment'
                """,
                (now, order_id, user_id),
            )
            return cur.rowcount > 0

    def record_bank_transaction(
        self,
        utr: str,
        amount: float,
        source: str,
        raw_text: str,
    ) -> tuple[BankTransaction, bool]:
        """Insert a bank transaction if UTR is new. Returns (tx, was_created)."""
        now = _utc_now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM bank_transactions WHERE utr = ?", (utr,)
            ).fetchone()
            if existing:
                conn.execute("COMMIT")
                return self._row_to_tx(existing), False

            conn.execute(
                """
                INSERT INTO bank_transactions (utr, amount, source, raw_text, received_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (utr, amount, source, raw_text, now),
            )
            row = conn.execute(
                "SELECT * FROM bank_transactions WHERE utr = ?", (utr,)
            ).fetchone()
            conn.execute("COMMIT")
            return self._row_to_tx(row), True

    def try_auto_verify_order(self, order_id: str, utr: str) -> tuple[bool, str, Optional[Order]]:
        """Atomically match an order against an unclaimed bank transaction with matching UTR and amount."""
        now = _utc_now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            order_row = conn.execute(
                "SELECT * FROM orders WHERE order_id = ?", (order_id,)
            ).fetchone()
            if not order_row:
                conn.execute("ROLLBACK")
                return False, "order_not_found", None

            order = self._row_to_order(order_row)
            if order.status == "verified":
                conn.execute("COMMIT")
                return True, "already_verified", order

            tx_row = conn.execute(
                "SELECT * FROM bank_transactions WHERE utr = ?", (utr,)
            ).fetchone()
            if not tx_row:
                conn.execute("ROLLBACK")
                return False, "tx_not_found", order

            if tx_row["matched_order_id"] is not None:
                conn.execute("ROLLBACK")
                return False, "utr_already_claimed", order

            if float(tx_row["amount"]) + 0.01 < order.amount:
                conn.execute("ROLLBACK")
                return False, "amount_mismatch", order

            conn.execute(
                "UPDATE bank_transactions SET matched_order_id = ? WHERE id = ?",
                (order_id, tx_row["id"]),
            )
            conn.execute(
                """
                UPDATE orders
                SET utr = ?, status = 'verified', verified_by = 'auto_webhook', updated_at = ?
                WHERE order_id = ?
                """,
                (utr, now, order_id),
            )
            updated = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            conn.execute("COMMIT")
            return True, "verified", self._row_to_order(updated)

    def try_auto_verify_by_utr(self, utr: str) -> Optional[Order]:
        """When a webhook arrives after user submitted UTR, locate and verify the waiting order."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT order_id FROM orders
                WHERE utr = ? AND status = 'pending_verification'
                ORDER BY created_at DESC LIMIT 1
                """,
                (utr,),
            ).fetchone()
        if not row:
            return None
        ok, status, order = self.try_auto_verify_order(row["order_id"], utr)
        if ok and status == "verified":
            return order
        return None

    def admin_decide_order(self, order_id: str, admin_id: int, approve: bool) -> Optional[Order]:
        now = _utc_now()
        new_status = "verified" if approve else "rejected"
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if not row or row["status"] == "verified":
                conn.execute("ROLLBACK")
                return None
            conn.execute(
                """
                UPDATE orders
                SET status = ?, verified_by = ?, updated_at = ?
                WHERE order_id = ?
                """,
                (new_status, f"admin:{admin_id}", now, order_id),
            )
            if approve and row["utr"]:
                conn.execute(
                    """
                    UPDATE bank_transactions
                    SET matched_order_id = ?
                    WHERE utr = ? AND matched_order_id IS NULL
                    """,
                    (order_id, row["utr"]),
                )
            updated = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            conn.execute("COMMIT")
            return self._row_to_order(updated)

    def get_stats(self) -> Dict[str, Any]:
        with self._connect() as conn:
            total_orders = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
            verified_orders = conn.execute(
                "SELECT COUNT(*) FROM orders WHERE status = 'verified'"
            ).fetchone()[0]
            pending_orders = conn.execute(
                "SELECT COUNT(*) FROM orders WHERE status = 'pending_verification'"
            ).fetchone()[0]
            revenue = conn.execute(
                "SELECT COALESCE(SUM(amount), 0) FROM orders WHERE status = 'verified'"
            ).fetchone()[0]
            tx_count = conn.execute("SELECT COUNT(*) FROM bank_transactions").fetchone()[0]
            return {
                "total_orders": int(total_orders),
                "verified_orders": int(verified_orders),
                "pending_orders": int(pending_orders),
                "revenue": float(revenue),
                "tx_count": int(tx_count),
            }

    def list_approved_orders(self, limit: int = 20) -> List[tuple[Order, int]]:
        """Return recent approved (verified) orders along with how many manual deliveries were sent."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT o.*, COUNT(d.id) AS delivery_count
                FROM orders o
                LEFT JOIN order_deliveries d ON d.order_id = o.order_id
                WHERE o.status = 'verified'
                GROUP BY o.order_id
                ORDER BY o.updated_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [(self._row_to_order(r), int(r["delivery_count"])) for r in rows]

    def record_order_delivery(
        self,
        order_id: str,
        admin_id: int,
        media_type: str,
        file_id: Optional[str] = None,
        file_name: Optional[str] = None,
        text_content: Optional[str] = None,
    ) -> None:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO order_deliveries (
                    order_id, admin_id, media_type, file_id, file_name, text_content, delivered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (order_id, admin_id, media_type, file_id, file_name, text_content, now),
            )

    def get_setting(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM bot_settings WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    def is_maintenance_enabled(self) -> bool:
        return self.get_setting("maintenance_enabled", "0") == "1"

    def get_maintenance_message(self) -> str:
        msg = self.get_setting("maintenance_message", "").strip()
        return msg or DEFAULT_MAINTENANCE_MESSAGE

    def set_maintenance(self, enabled: bool, message: Optional[str] = None) -> None:
        self.set_setting("maintenance_enabled", "1" if enabled else "0")
        if message is not None:
            cleaned = message.strip()
            if cleaned:
                self.set_setting("maintenance_message", cleaned)

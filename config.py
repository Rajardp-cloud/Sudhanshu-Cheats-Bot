from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


@dataclass(frozen=True)
class Product:
    id: str
    name: str
    price: float
    description: str
    delivery_type: str  # "text", "link", or "file"
    delivery_content: str
    active: bool = True


@dataclass(frozen=True)
class Settings:
    bot_token: str
    admin_ids: set[int]
    qr_image_path: Path
    webhook_host: str
    webhook_port: int
    webhook_secret: str
    db_path: Path
    store_name: str
    products_path: Path


def _parse_admin_ids(raw: str) -> set[int]:
    ids: set[int] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned:
            ids.add(int(cleaned))
    return ids


def load_settings() -> Settings:
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if not bot_token:
        raise RuntimeError("BOT_TOKEN is missing in .env")

    admin_ids = _parse_admin_ids(os.getenv("ADMIN_IDS", ""))
    if not admin_ids:
        raise RuntimeError("ADMIN_IDS is missing in .env")

    qr_rel = os.getenv("QR_IMAGE_PATH", "assets/payment_qr.jpg").strip()
    db_rel = os.getenv("DB_PATH", "bot_data.db").strip()

    return Settings(
        bot_token=bot_token,
        admin_ids=admin_ids,
        qr_image_path=(BASE_DIR / qr_rel).resolve(),
        webhook_host=os.getenv("WEBHOOK_HOST", "0.0.0.0").strip(),
        webhook_port=int(os.getenv("PORT") or os.getenv("WEBHOOK_PORT", "8080")),
        webhook_secret=os.getenv("WEBHOOK_SECRET", "").strip(),
        db_path=(BASE_DIR / db_rel).resolve(),
        store_name=os.getenv("STORE_NAME", "Digital Store").strip(),
        products_path=BASE_DIR / "products.json",
    )


def load_products(products_path: Optional[Path] = None) -> List[Product]:
    path = products_path or (BASE_DIR / "products.json")
    with path.open("r", encoding="utf-8") as f:
        raw_items = json.load(f)

    products: List[Product] = []
    for item in raw_items:
        product = Product(
            id=str(item["id"]),
            name=str(item["name"]),
            price=float(item["price"]),
            description=str(item.get("description", "")),
            delivery_type=str(item.get("delivery_type", "text")).lower(),
            delivery_content=str(item.get("delivery_content", "")),
            active=bool(item.get("active", True)),
        )
        if product.active:
            products.append(product)
    return products


def get_product(product_id: str, products_path: Optional[Path] = None) -> Optional[Product]:
    for product in load_products(products_path):
        if product.id == product_id:
            return product
    return None


def format_inr(amount: float) -> str:
    if amount.is_integer():
        return f"₹{int(amount)}"
    return f"₹{amount:.2f}"

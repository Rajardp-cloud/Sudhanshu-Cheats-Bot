from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

# Keywords indicating an outgoing/debit alert rather than an incoming payment.
_DEBIT_WORDS = (
    "debited",
    "sent rs",
    "sent ₹",
    "sent inr",
    "paid rs",
    "paid ₹",
    "paid to",
    "spent",
    "withdrawn",
    "deducted",
    "payment of",
)
_CREDIT_WORDS = (
    "credited",
    "received",
    "deposited",
    "cr.",
    "cr ",
    "added to",
    "paid you",
)

_AMOUNT_PATTERNS = (
    re.compile(r"(?:rs\.?|inr|₹)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", re.IGNORECASE),
    re.compile(r"([0-9][0-9,]*(?:\.[0-9]{1,2})?)\s*(?:rs\.?|inr|₹)", re.IGNORECASE),
)

_UTR_PATTERNS = (
    re.compile(
        r"(?:utr|rrn|upi\s*ref(?:\s*no)?|ref(?:\s*no)?|txn\s*id|transaction\s*id|reference(?:\s*no)?)"
        r"[\s:#\-]*([A-Z0-9]{10,22})",
        re.IGNORECASE,
    ),
    # Standard 12-digit Indian UPI RRN/UTR (typically starts with 3-9 in recent years, e.g. 412345678901)
    re.compile(r"\b(\d{12})\b"),
)

_USER_UTR_RE = re.compile(r"^(?=.*\d)[A-Z0-9]{10,22}$")


@dataclass(frozen=True)
class ParsedPayment:
    amount: float
    utr: str
    is_credit: bool


def normalize_utr(raw_utr: str) -> Optional[str]:
    """Normalize and validate a user-entered UTR / transaction reference."""
    cleaned = re.sub(r"[\s\-]+", "", raw_utr.strip().upper())
    if _USER_UTR_RE.match(cleaned):
        return cleaned
    return None


def extract_user_utr(raw_input: str) -> Optional[str]:
    """Extract a UTR whether user entered only the UTR or a short phrase like 'UTR 412345678901'."""
    stripped = raw_input.strip()
    if re.fullmatch(r"[0-9\s\-]{10,28}", stripped):
        return normalize_utr(stripped)
    if len(stripped.split()) == 1:
        return normalize_utr(stripped)
    return extract_utr(stripped)


def looks_like_credit(text: str) -> bool:
    lowered = text.lower()
    has_credit = any(word in lowered for word in _CREDIT_WORDS)
    has_debit = any(word in lowered for word in _DEBIT_WORDS)
    if has_debit and not has_credit:
        return False
    return True


def extract_amount(text: str) -> Optional[float]:
    for pattern in _AMOUNT_PATTERNS:
        match = pattern.search(text)
        if match:
            raw_num = match.group(1).replace(",", "")
            try:
                value = float(raw_num)
                if value > 0:
                    return value
            except ValueError:
                continue
    return None


def extract_utr(text: str) -> Optional[str]:
    for pattern in _UTR_PATTERNS:
        match = pattern.search(text)
        if match:
            normalized = normalize_utr(match.group(1))
            if normalized:
                return normalized
    return None


def parse_payment_notification(
    raw_text: str,
    explicit_amount: Optional[float] = None,
    explicit_utr: Optional[str] = None,
) -> Optional[ParsedPayment]:
    """Parse an incoming bank SMS or UPI app notification."""
    if raw_text and not looks_like_credit(raw_text):
        return None

    amount = explicit_amount if explicit_amount and explicit_amount > 0 else extract_amount(raw_text)
    utr = normalize_utr(explicit_utr) if explicit_utr else extract_utr(raw_text)

    if amount is None or not utr:
        return None

    return ParsedPayment(amount=round(amount, 2), utr=utr, is_credit=True)

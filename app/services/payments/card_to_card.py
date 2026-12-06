"""Blu Bank Card-to-Card payment orders, SMS parser, and Telegram notifications."""

from dataclasses import dataclass
from datetime import datetime, timezone
import random
import re
import uuid

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import PaymentOrder
from app.services.memory.store import get_or_create_memory

_DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_DEBIT_WORDS = ("برداشت", "انتقال از حساب", "خرید", "کسر")
_DEPOSIT_CUES = ("واریز", "انتقال به حساب", "دریافت", "نشست", "مبلغ", "+")


@dataclass
class ParsedDeposit:
    amount_toman: int
    raw_amount: int
    unit: str
    tracking_code: str = ""


def parse_blu_bank_sms(sms_text: str, sender: str = "") -> ParsedDeposit | None:
    """Parse an incoming Blu Bank / Iranian bank deposit SMS into Toman."""
    _ = sender
    norm = (sms_text or "").translate(_DIGIT_MAP)
    if any(w in norm for w in _DEBIT_WORDS):
        return None
    if not any(c in norm for c in _DEPOSIT_CUES):
        return None

    # Prefer explicit currency match first
    unit = ""
    raw_amount = 0
    m = re.search(r"([+]?\s*[\d,٬]+)\s*(ریال|ريال|IRR|تومان|تومن)", norm, re.IGNORECASE)
    if m:
        digits = re.sub(r"[^\d]", "", m.group(1))
        if digits:
            raw_amount = int(digits)
            u_raw = m.group(2).lower()
            unit = "rial" if u_raw in ("ریال", "ريال", "irr") else "toman"
    else:
        # Fallback: first multi-digit amount (e.g. "+2,904,120" or "مبلغ 290,412")
        for num_m in re.finditer(r"[+]?\s*(\d[\d,٬]{3,})", norm):
            digits = re.sub(r"[^\d]", "", num_m.group(1))
            if digits and len(digits) >= 5:
                raw_amount = int(digits)
                break

    if raw_amount <= 0:
        return None

    if unit == "rial":
        amount_toman = raw_amount // 10
    elif unit == "toman":
        amount_toman = raw_amount
    elif raw_amount >= 100_000 and raw_amount % 10 == 0:
        # Blu Bank sends amounts in Rials by default
        amount_toman = raw_amount // 10
        unit = "rial"
    else:
        amount_toman = raw_amount
        unit = "ambiguous"

    trk_m = re.search(r"(?:پیگیری|مرجع)\s*[:\-]?\s*(\d{4,})", norm)
    tracking_code = trk_m.group(1) if trk_m else ""
    return ParsedDeposit(amount_toman=amount_toman, raw_amount=raw_amount, unit=unit, tracking_code=tracking_code)


async def create_payment_order(
    db: AsyncSession,
    user_id: str,
    base_amount_toman: int | None = None,
    plan_name: str = "pro",
) -> PaymentOrder:
    """Create a pending Card-to-Card order with a unique 3-digit Toman suffix for SMS matching."""
    base = int(base_amount_toman or settings.payment_default_amount_toman)
    existing = set(
        (await db.execute(select(PaymentOrder.payable_amount_toman).where(PaymentOrder.status == "pending"))).scalars().all()
    )
    payable = base + random.randint(101, 999)
    for _ in range(50):
        if payable not in existing:
            break
        payable = base + random.randint(101, 999)

    order = PaymentOrder(
        id=f"PAY-{uuid.uuid4().hex[:6].upper()}",
        user_id=user_id,
        plan_name=plan_name,
        base_amount_toman=base,
        payable_amount_toman=payable,
        status="pending",
    )
    db.add(order)
    await db.commit()
    await db.refresh(order)
    return order


async def confirm_payment_order(
    db: AsyncSession,
    order_id: str,
    source: str,
    sms_raw_text: str = "",
) -> PaymentOrder | None:
    """Mark a PaymentOrder confirmed and grant the plan rule on UserMemory."""
    order = (await db.execute(select(PaymentOrder).where(PaymentOrder.id == order_id))).scalar_one_or_none()
    if order is None:
        return None
    order.status = "confirmed"
    order.confirmation_source = source
    if sms_raw_text:
        order.sms_raw_text = sms_raw_text[:2000]
    order.confirmed_at = datetime.now(timezone.utc)

    mem = await get_or_create_memory(db, order.user_id)
    rules = [r for r in (mem.user_rules or []) if not r.startswith("paid_plan=")]
    rules.append(f"paid_plan={order.plan_name}")
    mem.user_rules = rules[:10]
    await db.commit()
    await db.refresh(order)
    return order


async def reject_payment_order(db: AsyncSession, order_id: str, source: str) -> PaymentOrder | None:
    """Mark a PaymentOrder rejected."""
    order = (await db.execute(select(PaymentOrder).where(PaymentOrder.id == order_id))).scalar_one_or_none()
    if order is None:
        return None
    order.status = "rejected"
    order.confirmation_source = source
    await db.commit()
    await db.refresh(order)
    return order


async def match_sms_to_pending_order(db: AsyncSession, sms_text: str, sender: str = "") -> PaymentOrder | None:
    """Match an incoming deposit SMS by unique payable_amount_toman and confirm the newest pending order."""
    parsed = parse_blu_bank_sms(sms_text, sender=sender)
    if parsed is None:
        return None

    candidates = [parsed.amount_toman]
    if parsed.unit == "ambiguous" and parsed.raw_amount != parsed.amount_toman:
        candidates.append(parsed.raw_amount)

    order = (
        await db.execute(
            select(PaymentOrder)
            .where(PaymentOrder.status == "pending", PaymentOrder.payable_amount_toman.in_(candidates))
            .order_by(PaymentOrder.created_at.desc())
        )
    ).scalar_one_or_none()
    if order is None:
        return None
    return await confirm_payment_order(db, order.id, source="sms_webhook", sms_raw_text=sms_text)


async def notify_telegram_chat(chat_id: str, text: str) -> bool:
    """Send a Telegram message via Bot API if telegram_bot_token and numeric chat_id are configured."""
    if not settings.telegram_bot_token or not chat_id:
        return False
    url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"})
            return resp.status_code == 200
    except Exception:
        return False

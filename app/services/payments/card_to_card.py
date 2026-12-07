"""Blu Bank Card-to-Card payment orders, SMS parser, and Telegram notifications."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import random
import re
import uuid

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import PaymentOrder, UserMemory, UserWallet
from app.services.memory.store import get_or_create_memory

_DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_DEBIT_WORDS = ("برداشت", "انتقال از حساب", "خرید", "کسر")
_DEPOSIT_CUES = ("واریز", "انتقال به حساب", "دریافت", "نشست", "مبلغ", "+")

PRO_PACKAGE_CREDITS: dict[str, int] = {
    "cv": 1,
    "cv_edits": 3,
    "sop": 1,
    "sop_edits": 3,
    "rec": 2,
    "rec_edits": 3,
}

PAYMENT_PLANS: dict[str, dict] = {
    "pro": {
        "price_toman": 3_000_000,
        "title_fa": "🎁 پکیج کامل اپلای (۱ رزومه + ۱ SOP + ۲ توصیه‌نامه + ۹ ویرایش)",
        "title_en": "🎁 Full Apply Package (1 CV + 1 SOP + 2 Recs + 9 Edits)",
        "credits": PRO_PACKAGE_CREDITS,
    },
    "new_cv": {
        "price_toman": 1_200_000,
        "title_fa": "📄 رزومه جدید + ۳ ویرایش",
        "title_en": "📄 New CV + 3 Edits",
        "credits": {"cv": 1, "cv_edits": 3},
    },
    "new_sop": {
        "price_toman": 1_200_000,
        "title_fa": "✍️ SOP جدید + ۳ ویرایش",
        "title_en": "✍️ New SOP + 3 Edits",
        "credits": {"sop": 1, "sop_edits": 3},
    },
    "new_rec": {
        "price_toman": 900_000,
        "title_fa": "📨 توصیه‌نامه جدید + ۳ ویرایش",
        "title_en": "📨 New Recommendation + 3 Edits",
        "credits": {"rec": 1, "rec_edits": 3},
    },
    "cv_edits": {
        "price_toman": 450_000,
        "title_fa": "✏️ ۳ ویرایش رزومه (CV)",
        "title_en": "✏️ 3 CV Edits",
        "credits": {"cv_edits": 3},
    },
    "sop_edits": {
        "price_toman": 450_000,
        "title_fa": "✏️ ۳ ویرایش انگیزه‌نامه (SOP)",
        "title_en": "✏️ 3 SOP Edits",
        "credits": {"sop_edits": 3},
    },
    "rec_edits": {
        "price_toman": 350_000,
        "title_fa": "✏️ ۳ ویرایش توصیه‌نامه",
        "title_en": "✏️ 3 Recommendation Edits",
        "credits": {"rec_edits": 3},
    },
    "edits_bundle": {
        "price_toman": 990_000,
        "title_fa": "⚡ پکیج ۹ ویرایش (۳ CV + ۳ SOP + ۳ توصیه‌نامه)",
        "title_en": "⚡ 9-Edit Bundle (3 CV + 3 SOP + 3 Rec)",
        "credits": {"cv_edits": 3, "sop_edits": 3, "rec_edits": 3},
    },
}


def get_wallet(mem: UserMemory) -> dict[str, int]:
    """Read current credit balances from UserMemory.fact_bank['_wallet']."""
    if settings.is_free_user(mem.user_id):
        return {k: 999 for k in PRO_PACKAGE_CREDITS}
    raw = (mem.fact_bank or {}).get("_wallet") or {}
    return {k: int(raw.get(k, 0)) for k in PRO_PACKAGE_CREDITS}


def grant_plan_credits(mem: UserMemory, plan_name: str) -> dict[str, int]:
    """Add credits for the purchased plan to UserMemory wallet."""
    plan = PAYMENT_PLANS.get(plan_name) or PAYMENT_PLANS["pro"]
    fb = dict(mem.fact_bank or {})
    wallet = get_wallet(mem)
    for k, v in plan["credits"].items():
        wallet[k] = wallet.get(k, 0) + v
    fb["_wallet"] = wallet
    mem.fact_bank = fb
    return wallet


def grant_pro_package(mem: UserMemory) -> dict[str, int]:
    """Add 3M Toman Pro package credits to UserMemory wallet."""
    return grant_plan_credits(mem, "pro")


def consume_wallet_credit(mem: UserMemory, key: str) -> bool:
    """Decrement a wallet credit if > 0, returning True when consumed."""
    if settings.is_free_user(mem.user_id):
        return True
    fb = dict(mem.fact_bank or {})
    wallet = get_wallet(mem)
    if wallet.get(key, 0) <= 0:
        return False
    wallet[key] -= 1
    fb["_wallet"] = wallet
    mem.fact_bank = fb
    return True


async def get_wallet_db(db: AsyncSession, user_id: str) -> dict[str, int]:
    """Read current credit balances from UserWallet (migrating any legacy fact_bank['_wallet'])."""
    if settings.is_free_user(user_id):
        return {k: 999 for k in PRO_PACKAGE_CREDITS}
    row = (await db.execute(select(UserWallet).where(UserWallet.user_id == user_id))).scalar_one_or_none()
    if row is not None:
        raw = row.credits or {}
        return {k: int(raw.get(k, 0)) for k in PRO_PACKAGE_CREDITS}
    # Legacy fallback if user had credits in UserMemory.fact_bank['_wallet']
    mem = (await db.execute(select(UserMemory).where(UserMemory.user_id == user_id))).scalar_one_or_none()
    if mem is not None and isinstance((mem.fact_bank or {}).get("_wallet"), dict):
        legacy = {k: int((mem.fact_bank["_wallet"]).get(k, 0)) for k in PRO_PACKAGE_CREDITS}
        row = UserWallet(user_id=user_id, credits=legacy)
        db.add(row)
        await db.flush()
        return legacy
    return {k: 0 for k in PRO_PACKAGE_CREDITS}


async def grant_plan_credits_db(db: AsyncSession, user_id: str, plan_name: str) -> dict[str, int]:
    """Add plan credits directly into independent UserWallet table."""
    plan = PAYMENT_PLANS.get(plan_name) or PAYMENT_PLANS["pro"]
    wallet = await get_wallet_db(db, user_id)
    if settings.is_free_user(user_id):
        return wallet
    for k, v in plan["credits"].items():
        wallet[k] = wallet.get(k, 0) + v
    row = (await db.execute(select(UserWallet).where(UserWallet.user_id == user_id))).scalar_one_or_none()
    if row is None:
        row = UserWallet(user_id=user_id, credits=wallet)
        db.add(row)
    else:
        row.credits = dict(wallet)
    await db.flush()
    return wallet


async def consume_wallet_credit_db(db: AsyncSession, user_id: str, key: str) -> bool:
    """Decrement a credit from independent UserWallet table if > 0."""
    if settings.is_free_user(user_id):
        return True
    wallet = await get_wallet_db(db, user_id)
    if wallet.get(key, 0) <= 0:
        return False
    wallet[key] -= 1
    row = (await db.execute(select(UserWallet).where(UserWallet.user_id == user_id))).scalar_one_or_none()
    if row is None:
        row = UserWallet(user_id=user_id, credits=wallet)
        db.add(row)
    else:
        row.credits = dict(wallet)
    await db.flush()
    return True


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

    # Prefer explicit currency match first (supports comma, Persian separator, and dots like 3.000.412)
    unit = ""
    raw_amount = 0
    m = re.search(r"([+]?\s*[\d,٬.]+)\s*(ریال|ريال|IRR|تومان|تومن)", norm, re.IGNORECASE)
    if m:
        digits = re.sub(r"[^\d]", "", m.group(1))
        if digits:
            raw_amount = int(digits)
            u_raw = m.group(2).lower()
            unit = "rial" if u_raw in ("ریال", "ريال", "irr") else "toman"
    else:
        # Fallback: first multi-digit amount (e.g. "+30.004.120" or "مبلغ 3.000.412")
        for num_m in re.finditer(r"[+]?\s*(\d[\d,٬.]{3,})", norm):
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
    elif raw_amount >= 10_000_000 and raw_amount % 10 == 0:
        # Blu Bank sends amounts in Rials by default (extra 0)
        amount_toman = raw_amount // 10
        unit = "rial"
    elif raw_amount >= 100_000 and raw_amount % 10 == 0:
        amount_toman = raw_amount // 10
        unit = "ambiguous"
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
    plan_cfg = PAYMENT_PLANS.get(plan_name)
    default_price = plan_cfg["price_toman"] if plan_cfg else settings.payment_default_amount_toman
    base = int(base_amount_toman or default_price)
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
    await grant_plan_credits_db(db, order.user_id, order.plan_name)
    grant_plan_credits(mem, order.plan_name)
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

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=30)
    orders = (
        await db.execute(
            select(PaymentOrder)
            .where(PaymentOrder.status == "pending", PaymentOrder.payable_amount_toman.in_(candidates))
            .order_by(PaymentOrder.created_at.desc())
        )
    ).scalars().all()
    order = None
    for cand in orders:
        created = cand.created_at.replace(tzinfo=timezone.utc) if cand.created_at and cand.created_at.tzinfo is None else cand.created_at
        if created is not None and created >= cutoff:
            order = cand
            break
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

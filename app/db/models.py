from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import JSON, Boolean, DateTime, Float, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class UniversityKnowledge(Base):
    """Cached university + degree profile (courses, labs, professors, verified logo & header)."""

    __tablename__ = "university_knowledge"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    cache_key: Mapped[str] = mapped_column(String(255), unique=True, index=True)  # country:uni_slug:deg1:deg2
    country: Mapped[str] = mapped_column(String(120), index=True)
    university_name: Mapped[str] = mapped_column(String(255), index=True)
    university_slug: Mapped[str] = mapped_column(String(160), index=True)
    degrees: Mapped[list] = mapped_column(JSON, default=list)

    official_domain: Mapped[str] = mapped_column(String(255), default="")
    city: Mapped[str] = mapped_column(String(120), default="")
    logo_url: Mapped[str] = mapped_column(String(512), default="")
    logo_path: Mapped[str] = mapped_column(String(512), default="")
    logo_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    header_details: Mapped[dict] = mapped_column(JSON, default=dict)

    courses: Mapped[list] = mapped_column(JSON, default=list)
    labs: Mapped[list] = mapped_column(JSON, default=list)
    professors: Mapped[list] = mapped_column(JSON, default=list)  # [{name, topic, papers}]
    priorities: Mapped[list] = mapped_column(JSON, default=list)
    raw_sources: Mapped[list] = mapped_column(JSON, default=list)

    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)


class UserMemory(Base):
    """Token-efficient two-tier memory (short-term working state + sliced VerifiedFactBank + terse rules)."""

    __tablename__ = "user_memories"

    user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    lang: Mapped[str] = mapped_column(String(8), default="fa")  # fa | en
    target_country: Mapped[str] = mapped_column(String(120), default="")
    target_university: Mapped[str] = mapped_column(String(255), default="")
    target_degrees: Mapped[list] = mapped_column(JSON, default=list)

    # Short-term working state (~150-250 tokens)
    current_step: Mapped[str] = mapped_column(String(64), default="start")
    pending_fields: Mapped[list] = mapped_column(JSON, default=list)
    turn_summaries: Mapped[list] = mapped_column(JSON, default=list)  # sliding window max 3

    # Long-term sliced VerifiedFactBank + up to 10 terse preference/correction rules
    fact_bank: Mapped[dict] = mapped_column(JSON, default=dict)
    user_rules: Mapped[list] = mapped_column(JSON, default=list)

    last_alignment_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)


class BackgroundJob(Base):
    """Persistent async job tracking for scraping, drafting, and PDF rendering."""

    __tablename__ = "background_jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(128), index=True)
    job_type: Mapped[str] = mapped_column(String(48))  # research | sop | recommendation | pdf
    status: Mapped[str] = mapped_column(String(24), default="queued")  # queued | running | completed | failed
    progress: Mapped[int] = mapped_column(Integer, default=0)
    message: Mapped[str] = mapped_column(String(255), default="")
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)


class PaymentOrder(Base):
    """Card-to-Card (Iran / Blu Bank) payment order with unique Toman amount for SMS auto-matching."""

    __tablename__ = "payment_orders"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # e.g. PAY-8F3A21
    user_id: Mapped[str] = mapped_column(String(128), index=True)
    plan_name: Mapped[str] = mapped_column(String(64), default="pro")
    base_amount_toman: Mapped[int] = mapped_column(Integer)
    payable_amount_toman: Mapped[int] = mapped_column(Integer, index=True)
    status: Mapped[str] = mapped_column(String(24), default="pending", index=True)  # pending | confirmed | rejected
    confirmation_source: Mapped[str] = mapped_column(String(32), default="")  # sms_webhook | admin_telegram | admin_api
    sms_raw_text: Mapped[str] = mapped_column(Text, default="")
    receipt_note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    confirmed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class UserWallet(Base):
    """Independent per-user credit wallet (never wiped when fact_bank is updated or replaced)."""

    __tablename__ = "user_wallets"

    user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    credits: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)


class UserDocumentDraft(Base):
    """Saved generated document & edit/suggestion state stored independently of VerifiedFactBank."""

    __tablename__ = "user_document_drafts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(128), index=True)
    doc_type: Mapped[str] = mapped_column(String(24), index=True)  # cv | sop | rec | ai_suggest
    doc_dict: Mapped[dict] = mapped_column(JSON, default=dict)
    extra: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

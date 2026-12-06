import uuid
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.cost_control import BudgetExceededError, cost_tracker
from app.db.models import BackgroundJob, PaymentOrder, UniversityKnowledge
from app.db.session import get_db
from app.schemas.facts import VerifiedFactBank
from app.services.cv.parser import parse_cv_deterministic
from app.services.drafting.agents import SectionedDraft
from app.services.evaluator.scorer import check_cross_doc_coverage, score_alignment_deterministic
from app.services.memory.store import build_prompt_context, get_or_create_memory, update_working_state, upsert_fact_slice
from app.services.payments.card_to_card import (
    confirm_payment_order,
    create_payment_order,
    match_sms_to_pending_order,
    notify_telegram_chat,
    reject_payment_order,
)
from app.services.recommender.service import generate_recommendation_document
from app.services.rendering.pdf_renderer import render_document_pdf
from app.services.search.logo_verifier import fetch_and_verify_university_header
from app.services.search.university_research import make_cache_key, research_university_profile, slugify
from app.services.sop.service import generate_sop_document

router = APIRouter(prefix="/api/v1", tags=["apply-ai"])


class TargetResearchRequest(BaseModel):
    user_id: str = "default"
    country: str
    university: str
    degrees: list[str]


class EvaluateRequest(BaseModel):
    user_id: str = "default"
    sop_text: str = ""
    rec_text: str = ""


class DraftRequest(BaseModel):
    user_id: str = "default"
    draft_override: Optional[SectionedDraft] = None


class RenderPDFRequest(BaseModel):
    user_id: str = "default"
    doc_dict: dict
    page_size: str = "a4"
    doc_type: str = "cv"  # cv | sop | recommendation
    university_cache_key: Optional[str] = None
    home_university_name: Optional[str] = None


@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.post("/targets/research")
async def research_target(req: TargetResearchRequest, db: AsyncSession = Depends(get_db)) -> dict:
    mem = await get_or_create_memory(db, req.user_id)
    mem.target_country = req.country
    mem.target_university = req.university
    mem.target_degrees = req.degrees[:2]
    update_working_state(mem, step="target_researched", turn_summary=f"Target: {req.university} ({req.country})")
    await db.commit()

    uni = await research_university_profile(db, req.country, req.university, req.degrees)
    return {
        "cache_key": uni.cache_key,
        "university": uni.university_name,
        "city": uni.city,
        "official_domain": uni.official_domain,
        "logo_verified": uni.logo_verified,
        "logo_path": uni.logo_path,
        "courses": uni.courses,
        "labs": uni.labs,
        "professors": uni.professors,
    }


@router.post("/cv/parse")
async def parse_cv(
    user_id: str = Form("default"),
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
) -> dict:
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Empty CV file.")
    bank, gaps = parse_cv_deterministic(raw, file.filename or "cv.pdf")

    mem = await get_or_create_memory(db, user_id)
    mem.fact_bank = bank.model_dump()
    update_working_state(mem, step="cv_parsed", turn_summary="Parsed CV deterministically", pending_fields=gaps)
    await db.commit()

    return {"fact_bank": bank.model_dump(), "followup_questions": gaps}


@router.post("/evaluate")
async def evaluate_alignment(req: EvaluateRequest, db: AsyncSession = Depends(get_db)) -> dict:
    mem = await get_or_create_memory(db, req.user_id)
    bank = VerifiedFactBank.model_validate(mem.fact_bank or {})

    uni = None
    if mem.target_university:
        key = make_cache_key(mem.target_country or "eu", mem.target_university, mem.target_degrees or [])
        uni = (await db.execute(select(UniversityKnowledge).where(UniversityKnowledge.cache_key == key))).scalar_one_or_none()

    score = score_alignment_deterministic(bank, uni, sop_text=req.sop_text)
    mem.last_alignment_score = float(score.total_score)
    await db.commit()

    cross = check_cross_doc_coverage(bank, req.sop_text, req.rec_text) if (req.sop_text and req.rec_text) else None
    return {
        "alignment": score.model_dump(),
        "cross_doc_coverage": cross.model_dump() if cross else None,
    }


@router.post("/drafts/sop")
async def draft_sop(req: DraftRequest, db: AsyncSession = Depends(get_db)) -> dict:
    mem = await get_or_create_memory(db, req.user_id)
    bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
    ctx = build_prompt_context(mem, ["identity", "education", "projects", "sop_inputs"])
    meta = {
        "name": bank.identity.full_name or "Applicant",
        "contact": " | ".join(x for x in [bank.identity.city_country, bank.identity.email, bank.identity.github] if x),
        "title": f"Statement of Purpose - {mem.target_university or 'Target Program'}",
    }
    try:
        doc_dict, plain, stats = await generate_sop_document(ctx, meta, user_id=req.user_id, draft_override=req.draft_override)
    except BudgetExceededError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    upsert_fact_slice(mem, "sop_themes_summary", plain[:300])
    await db.commit()

    return {"doc": doc_dict, "text": plain, "stats": stats, "daily_spend_usd": cost_tracker.get_user_spend(req.user_id)}


@router.post("/drafts/recommendation")
async def draft_recommendation(req: DraftRequest, db: AsyncSession = Depends(get_db)) -> dict:
    mem = await get_or_create_memory(db, req.user_id)
    bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
    ctx = build_prompt_context(mem, ["identity", "education", "ta_experience", "rec_inputs", "sop_themes_summary"])
    meta = {
        "name": bank.rec_inputs.professor_name or "Faculty Referee",
        "contact": bank.rec_inputs.department or (bank.education[0].university if bank.education else ""),
        "title": f"Letter of Recommendation for {bank.identity.full_name or 'Applicant'}",
    }
    try:
        doc_dict, plain, stats = await generate_recommendation_document(ctx, meta, user_id=req.user_id, draft_override=req.draft_override)
    except BudgetExceededError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    return {"doc": doc_dict, "text": plain, "stats": stats, "daily_spend_usd": cost_tracker.get_user_spend(req.user_id)}


@router.post("/render/pdf")
async def render_pdf_endpoint(req: RenderPDFRequest, db: AsyncSession = Depends(get_db)) -> FileResponse:
    logo_path = None
    if req.doc_type == "recommendation":
        home_uni = req.home_university_name
        if not home_uni:
            mem = await get_or_create_memory(db, req.user_id)
            bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
            home_uni = bank.education[0].university if bank.education else ""
        if home_uni:
            header = await fetch_and_verify_university_header(home_uni, slugify(home_uni))
            if header.logo_verified and header.logo_path:
                logo_path = header.logo_path

    out_pdf: Path = settings.outputs_dir / f"{uuid.uuid4()}.pdf"
    ver = render_document_pdf(req.doc_dict, out_pdf, page_size_name=req.page_size, logo_path=logo_path)
    if not ver.is_valid:
        raise HTTPException(status_code=500, detail="Rendered PDF failed pypdf verification.")

    return FileResponse(path=out_pdf, media_type="application/pdf", filename=out_pdf.name)


@router.get("/jobs/{job_id}")
async def get_job_status(job_id: str, db: AsyncSession = Depends(get_db)) -> dict:
    job = (await db.execute(select(BackgroundJob).where(BackgroundJob.id == job_id))).scalar_one_or_none()
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    return {"id": job.id, "status": job.status, "progress": job.progress, "result": job.result, "error": job.error}


class CreatePaymentOrderRequest(BaseModel):
    user_id: str
    amount_toman: Optional[int] = None
    plan_name: str = "pro"


class SMSWebhookPayload(BaseModel):
    sender: str = ""
    from_: str = ""
    text: str = ""
    content: str = ""
    msg: str = ""
    message: str = ""


def _require_secret(provided: str, expected: str, label: str) -> None:
    if expected and provided != expected:
        raise HTTPException(status_code=401, detail=f"Invalid {label}.")


@router.post("/payments/orders")
async def api_create_payment_order(req: CreatePaymentOrderRequest, db: AsyncSession = Depends(get_db)) -> dict:
    order = await create_payment_order(db, user_id=req.user_id, base_amount_toman=req.amount_toman, plan_name=req.plan_name)
    return {
        "order_id": order.id,
        "user_id": order.user_id,
        "plan_name": order.plan_name,
        "base_amount_toman": order.base_amount_toman,
        "payable_amount_toman": order.payable_amount_toman,
        "card_number": settings.payment_card_number,
        "card_holder": settings.payment_card_holder,
        "iban": settings.payment_iban,
        "status": order.status,
    }


@router.post("/payments/sms-webhook")
async def api_payment_sms_webhook(
    payload: SMSWebhookPayload,
    db: AsyncSession = Depends(get_db),
    x_sms_token: str = Header(default=""),
    token: str = Query(default=""),
) -> dict:
    _require_secret(x_sms_token or token, settings.payment_sms_webhook_secret, "SMS webhook token")
    sms_text = payload.text or payload.content or payload.msg or payload.message
    sender = payload.sender or payload.from_
    order = await match_sms_to_pending_order(db, sms_text=sms_text, sender=sender)
    if order is None:
        return {"matched": False}
    if order.user_id.isdigit():
        await notify_telegram_chat(
            order.user_id,
            f"✅ پرداخت شما تایید شد! (کد سفارش: <code>{order.id}</code> | مبلغ: {order.payable_amount_toman:,} تومان)",
        )
    if settings.admin_telegram_chat_id:
        await notify_telegram_chat(
            settings.admin_telegram_chat_id,
            f"🤖 <b>تایید خودکار با پیامک بلوبانک</b>\nسفارش: <code>{order.id}</code>\nکاربر: <code>{order.user_id}</code>\nمبلغ: <b>{order.payable_amount_toman:,} تومان</b>",
        )
    return {
        "matched": True,
        "order_id": order.id,
        "user_id": order.user_id,
        "amount_toman": order.payable_amount_toman,
        "status": order.status,
    }


@router.get("/payments/pending")
async def api_list_pending_payments(
    db: AsyncSession = Depends(get_db),
    x_admin_token: str = Header(default=""),
) -> dict:
    _require_secret(x_admin_token, settings.payment_admin_api_secret, "admin token")
    rows = (
        await db.execute(select(PaymentOrder).where(PaymentOrder.status == "pending").order_by(PaymentOrder.created_at.desc()))
    ).scalars().all()
    return {
        "orders": [
            {
                "order_id": r.id,
                "user_id": r.user_id,
                "plan_name": r.plan_name,
                "payable_amount_toman": r.payable_amount_toman,
                "receipt_note": r.receipt_note,
                "created_at": r.created_at.isoformat() if r.created_at else "",
            }
            for r in rows
        ]
    }


@router.post("/payments/{order_id}/confirm")
async def api_confirm_payment(
    order_id: str,
    db: AsyncSession = Depends(get_db),
    x_admin_token: str = Header(default=""),
) -> dict:
    _require_secret(x_admin_token, settings.payment_admin_api_secret, "admin token")
    order = await confirm_payment_order(db, order_id=order_id, source="admin_api")
    if order is None:
        raise HTTPException(status_code=404, detail="Payment order not found.")
    if order.user_id.isdigit():
        await notify_telegram_chat(
            order.user_id,
            f"✅ پرداخت شما توسط ادمین تایید شد! (کد سفارش: <code>{order.id}</code> | مبلغ: {order.payable_amount_toman:,} تومان)",
        )
    return {"order_id": order.id, "user_id": order.user_id, "status": order.status, "confirmation_source": order.confirmation_source}


@router.post("/payments/{order_id}/reject")
async def api_reject_payment(
    order_id: str,
    db: AsyncSession = Depends(get_db),
    x_admin_token: str = Header(default=""),
) -> dict:
    _require_secret(x_admin_token, settings.payment_admin_api_secret, "admin token")
    order = await reject_payment_order(db, order_id=order_id, source="admin_api")
    if order is None:
        raise HTTPException(status_code=404, detail="Payment order not found.")
    if order.user_id.isdigit():
        await notify_telegram_chat(
            order.user_id,
            f"❌ رسید پرداخت شما (<code>{order.id}</code>) تایید نشد. لطفاً با {settings.admin_telegram_username} تماس بگیرید.",
        )
    return {"order_id": order.id, "user_id": order.user_id, "status": order.status}

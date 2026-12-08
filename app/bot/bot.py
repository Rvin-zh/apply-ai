"""Aiogram v3 Telegram bot with 3-step target intake, answer validation, render lock, and full CV/SOP/Recommendation flows."""

import asyncio
import html
import json
import re
from pathlib import Path
import uuid

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    MenuButtonCommands,
    Message,
    ReplyKeyboardMarkup,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.cost_control import BudgetExceededError
from app.core.logging import logger
from app.db.models import PaymentOrder, UniversityKnowledge, UserMemory
from app.db.session import async_session_factory, init_db
from app.i18n import t
from app.schemas.facts import EducationEntry, ProjectEntry, RecommendationInputs, SOPInputs, VerifiedFactBank
from app.services.cv.enhancer import apply_cv_improvements, apply_user_doc_edit, generate_structured_cv_layout, translate_ta_to_english, translate_volunteer_to_english
from app.services.cv.parser import parse_cv_deterministic
from app.services.drafting.validator import validate_step_answer
from app.services.evaluator.scorer import evaluate_cv_comprehensive
from app.services.memory.store import (
    build_prompt_context,
    get_latest_document_draft,
    get_or_create_memory,
    save_document_draft,
    update_working_state,
    upsert_fact_slice,
)
from app.services.payments.card_to_card import (
    PAYMENT_PLANS,
    confirm_payment_order,
    consume_wallet_credit_db,
    create_payment_order,
    get_wallet_db,
    reject_payment_order,
)
from app.services.recommender.prof_lookup import find_professor_email, lookup_professor_candidates
from app.services.recommender.service import generate_recommendation_document
from app.services.rendering.docx_renderer import (
    render_academic_cv_docx,
    render_document_docx,
    render_recommendation_docx,
    verify_docx_pdf_parity,
)
from app.services.rendering.pdf_renderer import render_academic_cv_pdf, render_document_pdf
from app.services.search.logo_verifier import fetch_and_verify_university_header
from app.services.search.program_finder import discover_relevant_programmes
from app.services.search.router import MultiSearchRouter
from app.services.search.university_research import make_cache_key, research_university_profile, slugify
from app.services.sop.service import draft_sop_step_ai_answer, generate_sop_document

dp = Dispatcher()
_RENDERING_USERS: set[str] = set()


def channel_join_keyboard(lang: str = "fa") -> InlineKeyboardMarkup:
    if lang == "en":
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="📢 Join @applify_news", url=settings.required_channel_url)],
                [InlineKeyboardButton(text="✅ I Joined (Verify)", callback_data="channel:verify")],
            ]
        )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📢 عضویت در کانال @applify_news", url=settings.required_channel_url)],
            [InlineKeyboardButton(text="✅ عضو شدم (بررسی مجدد)", callback_data="channel:verify")],
        ]
    )


def _channel_gate_text(lang: str = "fa") -> str:
    if lang == "en":
        return (
            f"🔒 <b>Channel Membership Required</b>\n"
            f"To start and use ApplyAI, please join our official channel {settings.required_channel} first, "
            f"then tap <b>I Joined (Verify)</b>."
        )
    return (
        f"🔒 <b>عضویت الزامی در کانال اطلاع‌رسانی</b>\n"
        f"برای شروع و استفاده از ربات ApplyAI، ابتدا در کانال {settings.required_channel} عضو شوید و سپس دکمه <b>«✅ عضو شدم»</b> را بزنید."
    )


async def _is_channel_member(bot: Bot | None, user_id: int) -> bool:
    if bot is None or not settings.required_channel:
        return True
    try:
        member = await bot.get_chat_member(chat_id=settings.required_channel, user_id=user_id)
        status = getattr(member, "status", "")
        if hasattr(status, "value"):
            status = status.value
        if status in {"creator", "administrator", "member"}:
            return True
        if status == "restricted":
            return bool(getattr(member, "is_member", False))
        return False
    except Exception as exc:
        logger.warning("Channel membership check skipped due to API error: %s", exc)
        return True


class ChannelMembershipMiddleware(BaseMiddleware):
    """Require @applify_news channel membership before handling messages or callbacks."""

    async def __call__(self, handler, event, data):
        if isinstance(event, CallbackQuery):
            cdata = event.data or ""
            if cdata == "channel:verify" or cdata.startswith("pay_admin:"):
                return await handler(event, data)
        user = getattr(event, "from_user", None)
        bot: Bot | None = data.get("bot")
        if user is None or bot is None:
            return await handler(event, data)
        if await _is_channel_member(bot, user.id):
            return await handler(event, data)
        async with async_session_factory() as db:
            mem = await get_or_create_memory(db, str(user.id))
            lang = mem.lang or "fa"
        msg_txt = _channel_gate_text(lang)
        kb = channel_join_keyboard(lang)
        if isinstance(event, CallbackQuery):
            await event.answer("⚠️ ابتدا در کانال @applify_news عضو شوید." if lang == "fa" else "⚠️ Please join @applify_news first.", show_alert=True)
            if event.message:
                await event.message.answer(msg_txt, reply_markup=kb)
        elif isinstance(event, Message):
            await event.answer(msg_txt, reply_markup=kb)
        return None


dp.message.outer_middleware(ChannelMembershipMiddleware())
dp.callback_query.outer_middleware(ChannelMembershipMiddleware())


def language_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🇮🇷 فارسی", callback_data="lang:fa"),
                InlineKeyboardButton(text="🇺🇸 English", callback_data="lang:en"),
            ]
        ]
    )


def has_cv_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=t("btn_has_cv", lang), callback_data="cv_flow:upload"),
                InlineKeyboardButton(text=t("btn_no_cv", lang), callback_data="cv_flow:scratch"),
            ]
        ]
    )


def yes_no_keyboard(lang: str, prefix: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=t("btn_yes", lang), callback_data=f"{prefix}:yes"),
                InlineKeyboardButton(text=t("btn_no", lang), callback_data=f"{prefix}:no"),
            ]
        ]
    )


def skip_keyboard(lang: str, cb: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t("btn_skip", lang), callback_data=cb)]])


_COUNTRY_FA_MAP = {
    "آلمان": "Germany",
    "هلند": "Netherlands",
    "کانادا": "Canada",
    "سوئیس": "Switzerland",
    "انگلستان": "UK",
    "بریتانیا": "UK",
    "آمریکا": "USA",
    "ایالات متحده": "USA",
    "ایتالیا": "Italy",
    "فرانسه": "France",
    "سوئد": "Sweden",
    "اتریش": "Austria",
    "استرالیا": "Australia",
    "اسپانیا": "Spain",
}


def _normalize_country(text: str) -> str:
    cleaned = text.strip()
    return _COUNTRY_FA_MAP.get(cleaned, cleaned)


def improve_q_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("btn_ai_fill", lang), callback_data="improve:ai_fill")],
            [InlineKeyboardButton(text=t("btn_skip", lang), callback_data="improve:skip")],
        ]
    )


def rec_email_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("btn_find_rec_email", lang), callback_data="rec:find_email")],
            [InlineKeyboardButton(text=t("btn_skip", lang), callback_data="rec:skip_email")],
        ]
    )


def actions_keyboard(lang: str, show_improve: bool = True, is_improved: bool = False) -> InlineKeyboardMarkup:
    rows = []
    if show_improve:
        rows.append([InlineKeyboardButton(text=t("btn_improve_cv", lang), callback_data="flow:improve_cv")])
    if not is_improved:
        rows.append([InlineKeyboardButton(text=t("btn_generate_pdf", lang), callback_data="render:cv")])
    rows.append(
        [
            InlineKeyboardButton(text=t("btn_draft_sop", lang), callback_data="flow:sop"),
            InlineKeyboardButton(text=t("btn_draft_rec", lang), callback_data="flow:rec"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _draft_output_dir(user_id: str) -> Path:
    out_dir = settings.outputs_dir / f"{user_id}_{uuid.uuid4().hex[:8]}"
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir


def _set_user_rule_kv(mem: UserMemory, key: str, value: str | None) -> None:
    rules = [r for r in (mem.user_rules or []) if not r.startswith(f"{key}=")]
    if value is not None:
        rules.append(f"{key}={value}")
    mem.user_rules = rules[-10:]


def _get_user_rule_kv(mem: UserMemory, key: str) -> str:
    prefix = f"{key}="
    for r in reversed(mem.user_rules or []):
        if r.startswith(prefix):
            return r.split("=", 1)[1]
    return ""


def _doc_edit_keyboard(lang: str, doc_type: str) -> InlineKeyboardMarkup:
    labels = {
        "cv": ("✏️ ویرایش رزومه", "✏️ Edit CV"),
        "sop": ("✏️ ویرایش SOP", "✏️ Edit SOP"),
        "rec": ("✏️ ویرایش توصیه‌نامه", "✏️ Edit Recommendation"),
    }
    lbl = labels.get(doc_type, ("✏️ ویرایش", "✏️ Edit"))[0 if lang == "fa" else 1]
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=lbl, callback_data=f"edit_doc:{doc_type}")]])


async def _render_and_send_cv(mem: UserMemory, target_msg: Message, db: AsyncSession | None = None) -> None:
    """Render both PDF and DOCX for the user's CV into a unique draft dir and save independently of fact_bank."""
    bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
    full_cv = await generate_structured_cv_layout(
        bank,
        user_id=mem.user_id,
        target_uni=mem.target_university,
        target_degrees=mem.target_degrees,
    )
    stem = _person_file_stem(full_cv.name or bank.identity.full_name, mem.user_id)
    out_dir = _draft_output_dir(mem.user_id)
    out_pdf: Path = out_dir / f"CV_{stem}.pdf"
    out_docx: Path = out_dir / f"CV_{stem}.docx"
    page_sz = "letter" if "letter" in (bank.cv_layout or "") else "a4"
    tgt_pages = 2 if "2page" in (bank.cv_layout or "") else 1
    cv_dict = full_cv.model_dump()
    if db is not None:
        await save_document_draft(db, mem.user_id, "cv", cv_dict, extra={"page_sz": page_sz, "tgt_pages": tgt_pages, "stem": stem})
        await db.commit()
    await asyncio.to_thread(render_academic_cv_pdf, cv_dict, out_pdf, page_size_name=page_sz, target_pages=tgt_pages)
    await asyncio.to_thread(render_academic_cv_docx, cv_dict, out_docx)
    await target_msg.answer_document(BufferedInputFile(out_pdf.read_bytes(), filename=out_pdf.name))
    await target_msg.answer_document(
        BufferedInputFile(out_docx.read_bytes(), filename=out_docx.name),
        reply_markup=_doc_edit_keyboard(mem.lang, "cv"),
    )


def build_cv_doc_dict(bank: VerifiedFactBank, mem: UserMemory) -> dict:
    """Build a complete, structured CV document dictionary from VerifiedFactBank."""
    contact_parts = [
        x
        for x in [
            bank.identity.city_country,
            bank.identity.phone,
            bank.identity.email,
            bank.identity.github,
            bank.identity.linkedin,
            bank.identity.scholar,
        ]
        if x
    ]
    section_order: list[str] = []
    section_titles: dict[str, str] = {}
    sections: dict[str, list[str]] = {}

    if bank.education:
        section_order.append("education")
        section_titles["education"] = "Education"
        sections["education"] = [
            " | ".join(
                p
                for p in [
                    f"{e.degree} {e.major}".strip(),
                    e.university,
                    f"GPA: {e.gpa}/{e.scale}" if e.gpa else "",
                    e.thesis_title,
                ]
                if p
            )
            for e in bank.education
        ]

    if bank.ta_experience.has_ta and bank.ta_experience.entries:
        section_order.append("ta")
        section_titles["ta"] = "Teaching Assistant Experience"
        sections["ta"] = [
            " - ".join(p for p in [e.get("course", ""), e.get("term", ""), e.get("duties", "")] if p)
            for e in bank.ta_experience.entries
        ]

    exp_lines = [
        " | ".join(p for p in [w.role, w.organization, f"{w.start_date}-{w.end_date}".strip("-")] if p)
        for w in [*bank.research_experience, *bank.work_experience]
    ]
    if exp_lines:
        section_order.append("experience")
        section_titles["experience"] = "Research & Work Experience"
        sections["experience"] = exp_lines

    if bank.projects:
        section_order.append("projects")
        section_titles["projects"] = "Technical Projects"
        sections["projects"] = [
            " - ".join(p for p in [pr.title, ", ".join(pr.stack), pr.verified_outcome, pr.url] if p)
            for pr in bank.projects
        ]

    if bank.volunteer_work.has_volunteer and bank.volunteer_work.entries:
        section_order.append("volunteer")
        section_titles["volunteer"] = "Volunteer & Community"
        sections["volunteer"] = [
            " - ".join(p for p in [v.get("org", ""), v.get("role", ""), v.get("summary", "")] if p)
            for v in bank.volunteer_work.entries
        ]

    if bank.skills or bank.languages:
        section_order.append("skills")
        section_titles["skills"] = "Skills & Languages"
        lines = []
        if bank.skills:
            lines.append("Technical Skills: " + ", ".join(bank.skills))
        if bank.languages:
            lines.append("Languages: " + ", ".join(bank.languages))
        sections["skills"] = lines

    if not section_order:
        section_order = ["summary"]
        section_titles = {"summary": "Profile"}
        sections = {"summary": [f"Applicant targeting {', '.join(mem.target_degrees or ['MSc'])} at {mem.target_university or 'target university'}."]}

    return {
        "metadata": {
            "name": bank.identity.full_name or "Applicant",
            "contact": " | ".join(contact_parts),
            "title": f"Curriculum Vitae - {mem.target_university or 'Academic Application'}",
        },
        "section_order": section_order,
        "section_titles": section_titles,
        "sections": sections,
    }


async def _send_score_card(
    db: AsyncSession,
    mem: UserMemory,
    target_msg: Message,
    edit: bool = False,
    is_improved: bool = False,
    changes_made: list[str] | None = None,
) -> None:
    bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
    uni = None
    if mem.target_university:
        key = make_cache_key(mem.target_country or "EU", mem.target_university, mem.target_degrees or [])
        uni = (await db.execute(select(UniversityKnowledge).where(UniversityKnowledge.cache_key == key))).scalar_one_or_none()

    prev = mem.last_alignment_score if is_improved else None
    score = await evaluate_cv_comprehensive(
        bank,
        uni,
        user_id=mem.user_id,
        lang=mem.lang,
        previous_score=prev,
        changes_made=changes_made,
    )
    mem.last_alignment_score = float(score.total_score)
    if score.improvement_questions:
        mem.pending_fields = score.improvement_questions
    update_working_state(mem, step="ready_to_render", turn_summary=f"Score={score.total_score}")
    await db.commit()

    strong_txt = "\n".join(f"  • {s}" for s in score.strong_points) or "  • -"
    gaps_txt = "\n".join(f"  • {g}" for g in score.gaps) or "  • -"
    card = t(
        "score_card",
        mem.lang,
        score=score.total_score,
        lexical=score.lexical_score,
        rubric=score.rubric_score,
        strong=strong_txt,
        gaps=gaps_txt,
    )
    if changes_made:
        imp_hdr = "✨ <b>موارد بهبودیافته در رزومه</b>" if mem.lang == "fa" else "✨ <b>What Was Improved</b>"
        imp_lines = "\n".join(f"  • {c}" for c in changes_made[:5])
        card += f"\n\n━━━━━━━━━━━━━━\n{imp_hdr}\n{imp_lines}"
    if score.detailed_explanation:
        summary_hdr = "📝 <b>خلاصه ارزیابی</b>" if mem.lang == "fa" else "📝 <b>Review Summary</b>"
        card += f"\n\n━━━━━━━━━━━━━━\n{summary_hdr}\n{score.detailed_explanation}"
    if score.total_score > 95:
        card += "\n\n" + t("cv_excellent_95", mem.lang, score=score.total_score)

    kb = actions_keyboard(mem.lang, show_improve=score.total_score <= 95, is_improved=is_improved)
    if edit:
        await target_msg.edit_text(card[:4000], reply_markup=kb)
    else:
        await target_msg.answer(card[:4000], reply_markup=kb)
    if is_improved:
        await _render_and_send_cv(mem, target_msg, db=db)


def _user_has_cv(bank: VerifiedFactBank) -> bool:
    return bool(
        bank.education
        or bank.projects
        or bank.work_experience
        or bank.research_experience
        or bank.skills
        or (bank.raw_cv_text or "").strip()
    )


_FA_DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def _parse_scratch_identity(text: str, bank: VerifiedFactBank) -> None:
    norm = text.translate(_FA_DIGIT_MAP)
    email_m = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", norm)
    if email_m:
        bank.identity.email = email_m.group(0).strip()
        norm = norm.replace(email_m.group(0), "")
    phone_m = re.search(r"\+?\d[\d\s\-()]{7,16}\d", norm)
    if phone_m:
        bank.identity.phone = phone_m.group(0).strip()
        norm = norm.replace(phone_m.group(0), "")
    for u in re.findall(r"(?:https?://)?(?:github\.com|linkedin\.com|scholar\.google\.com)/\S+", norm, re.IGNORECASE):
        full_u = u if u.startswith("http") else f"https://{u}"
        if "github.com" in full_u.lower():
            bank.identity.github = full_u
        elif "linkedin.com" in full_u.lower():
            bank.identity.linkedin = full_u
        elif "scholar.google" in full_u.lower():
            bank.identity.scholar = full_u
        norm = norm.replace(u, "")
    parts = [p.strip(" -|،,") for p in re.split(r"[,،\n|]+", norm) if p.strip(" -|،,")]
    if parts:
        bank.identity.full_name = parts[0]
    if len(parts) > 1:
        loc = parts[1]
        bank.identity.city_country = "Tehran, Iran" if loc == "تهران" else loc
    bank.raw_cv_text = f"{bank.raw_cv_text}\nIdentity: {text}".strip()


def _parse_scratch_education(text: str, bank: VerifiedFactBank) -> None:
    norm = text.translate(_FA_DIGIT_MAP)
    gpa, scale, thesis, year = "", "20", "", ""
    gpa_m = re.search(r"(?:gpa|معدل)?\s*:?\s*(\d{1,2}(?:\.\d{1,2})?)\s*(?:/|از|out of)\s*(\d{1,2}(?:\.\d+)?)", norm, re.IGNORECASE)
    if gpa_m:
        gpa, scale = gpa_m.group(1), gpa_m.group(2)
        norm = norm[: gpa_m.start()] + " " + norm[gpa_m.end() :]
    thesis_m = re.search(r"(?:thesis|پایان‌نامه|پروژه نهایی)\s*:?\s*([^,|،\n]+)", norm, re.IGNORECASE)
    if thesis_m:
        thesis = thesis_m.group(1).strip()
        norm = norm[: thesis_m.start()] + " " + norm[thesis_m.end() :]
    year_m = re.search(r"\b((?:19|20)\d{2}|1[34]\d{2})\b", norm)
    if year_m:
        year = year_m.group(1)
        norm = norm[: year_m.start()] + " " + norm[year_m.end() :]
    parts = [p.strip(" -|،,") for p in re.split(r"[,،\n|]+", norm) if p.strip(" -|،,")]
    degree_major = parts[0] if parts else text.strip()
    university = parts[1] if len(parts) > 1 else ""
    bank.education.append(
        EducationEntry(
            degree=degree_major,
            university=university,
            end_date=year,
            gpa=gpa,
            scale=scale,
            thesis_title=thesis,
        )
    )
    bank.raw_cv_text = f"{bank.raw_cv_text}\nEducation: {text}".strip()


def _parse_scratch_skills(text: str, bank: VerifiedFactBank) -> None:
    if "|" in text:
        skill_part, lang_part = text.split("|", 1)
        langs = [x.strip() for x in re.split(r"[,،]+", lang_part) if x.strip()]
        bank.languages = list(dict.fromkeys([*bank.languages, *langs]))
    else:
        skill_part = text
    skills = [x.strip() for x in re.split(r"[,،]+", skill_part) if x.strip()]
    bank.skills = list(dict.fromkeys([*bank.skills, *skills]))
    bank.raw_cv_text = f"{bank.raw_cv_text}\nSkills & Languages: {text}".strip()


def _parse_scratch_projects(text: str, bank: VerifiedFactBank) -> None:
    items = [re.sub(r"^(?:\d+[).]\s*|[-•]\s*)", "", p.strip()) for p in re.split(r"[|\n]+", text) if p.strip()]
    for item in items:
        url_m = re.search(r"(?:https?://)?github\.com/\S+", item, re.IGNORECASE)
        url = ""
        if url_m:
            u = url_m.group(0)
            url = u if u.startswith("http") else f"https://{u}"
        bank.projects.append(ProjectEntry(title=item[:120], verified_outcome=item, url=url))
    bank.raw_cv_text = f"{bank.raw_cv_text}\nProjects & Experience: {text}".strip()


def main_menu_keyboard(lang: str) -> InlineKeyboardMarkup:
    if lang == "fa":
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🚀 تنظیم هدف (دانشگاه و رشته)", callback_data="flow:setup")],
                [InlineKeyboardButton(text="📄 ساخت یا آپلود رزومه جدید", callback_data="flow:new_cv")],
                [
                    InlineKeyboardButton(text="✍️ نگارش SOP جدید", callback_data="flow:sop"),
                    InlineKeyboardButton(text="📨 نگارش توصیه‌نامه جدید", callback_data="flow:rec"),
                ],
                [
                    InlineKeyboardButton(text="💳 کیف پول و خرید پکیج", callback_data="flow:wallet"),
                    InlineKeyboardButton(text="🌐 تغییر زبان (EN / FA)", callback_data="flow:lang"),
                ],
                [InlineKeyboardButton(text="📢 کانال اخبار و آموزش (@applify_news)", url=settings.required_channel_url)],
            ]
        )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🚀 Target Setup (University & Programme)", callback_data="flow:setup")],
            [InlineKeyboardButton(text="📄 New / Update CV", callback_data="flow:new_cv")],
            [
                InlineKeyboardButton(text="✍️ New SOP", callback_data="flow:sop"),
                InlineKeyboardButton(text="📨 New Recommendation", callback_data="flow:rec"),
            ],
            [
                InlineKeyboardButton(text="💳 Wallet & Upgrade", callback_data="flow:wallet"),
                InlineKeyboardButton(text="🌐 Switch Language (EN / FA)", callback_data="flow:lang"),
            ],
            [InlineKeyboardButton(text="📢 News Channel (@applify_news)", url=settings.required_channel_url)],
        ]
    )


@dp.callback_query(F.data == "channel:verify")
async def cb_verify_channel(callback: CallbackQuery, bot: Bot) -> None:
    user_id = callback.from_user.id
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, str(user_id))
        lang = mem.lang or "fa"
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
        has_cv = _user_has_cv(bank)
    if not await _is_channel_member(bot, user_id):
        await callback.answer(
            "❌ هنوز در کانال @applify_news عضو نشده‌اید!" if lang == "fa" else "❌ You have not joined @applify_news yet!",
            show_alert=True,
        )
        return
    await callback.answer("✅ عضویت شما تایید شد!" if lang == "fa" else "✅ Membership verified!")
    if callback.message:
        await callback.message.edit_text(_menu_text(lang, has_cv), reply_markup=main_menu_keyboard(lang))


def _menu_text(lang: str, has_cv: bool) -> str:
    if lang == "fa":
        note = "✅ رزومه شما ثبت شده است." if has_cv else "ℹ️ توجه: برای نگارش <b>SOP</b> یا <b>توصیه‌نامه</b> ابتدا باید رزومه خود را آپلود کنید یا بسازید."
        return f"🏠 <b>منوی اصلی ApplyAI</b>\n{note}\n\nاز دکمه‌های زیر یا دستورات <code>/new_cv</code>، <code>/new_sop</code>، <code>/new_rec</code> و <code>/wallet</code> استفاده کنید:"
    note = "✅ Your CV is loaded." if has_cv else "ℹ️ Note: To draft an <b>SOP</b> or <b>Recommendation Letter</b>, please upload or build your CV first."
    return f"🏠 <b>ApplyAI Main Menu</b>\n{note}\n\nChoose an action below or use <code>/new_cv</code>, <code>/new_sop</code>, <code>/new_rec</code>, and <code>/wallet</code>:"


def persistent_reply_keyboard(lang: str = "fa") -> ReplyKeyboardMarkup:
    if lang == "en":
        rows = [
            [KeyboardButton(text="🏠 Main Menu"), KeyboardButton(text="🚀 Target Setup")],
            [KeyboardButton(text="📄 New CV"), KeyboardButton(text="📊 My Status")],
            [KeyboardButton(text="✍️ New SOP"), KeyboardButton(text="📨 New Recommendation")],
            [KeyboardButton(text="💳 Wallet")],
        ]
    else:
        rows = [
            [KeyboardButton(text="🏠 منوی اصلی"), KeyboardButton(text="🚀 تنظیم هدف")],
            [KeyboardButton(text="📄 رزومه جدید"), KeyboardButton(text="📊 وضعیت من")],
            [KeyboardButton(text="✍️ SOP جدید"), KeyboardButton(text="📨 توصیه‌نامه جدید")],
            [KeyboardButton(text="💳 کیف پول")],
        ]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, is_persistent=True)


@dp.message(CommandStart())
@dp.message(Command("menu"))
async def cmd_start(message: Message) -> None:
    user_id = str(message.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        if not mem.lang:
            mem.lang = "fa"
            await db.commit()
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
        has_cv = _user_has_cv(bank)
        lang = mem.lang
    await message.answer(_menu_text(lang, has_cv), reply_markup=main_menu_keyboard(lang))
    kb_hint = "👇 از دکمه‌های سریع پایین یا منوی دستورات (/) استفاده کنید:" if lang == "fa" else "👇 Quick actions:"
    await message.answer(kb_hint, reply_markup=persistent_reply_keyboard(lang))


@dp.message(Command("setup"))
async def cmd_setup(message: Message) -> None:
    user_id = str(message.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        update_working_state(mem, step="awaiting_degree_level")
        await db.commit()
        lang = mem.lang
    await message.answer(t("ask_degree_level", lang), reply_markup=degree_level_keyboard(lang))


@dp.message(Command("score"))
async def cmd_score(message: Message) -> None:
    user_id = str(message.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
        lang = mem.lang
        if not _user_has_cv(bank):
            update_working_state(mem, step="ask_has_cv")
            await db.commit()
            msg = (
                "📄 برای امتیازدهی و بررسی رزومه ابتدا فایل رزومه خود را بفرستید یا از صفر بسازید:"
                if lang == "fa"
                else "📄 Please upload or build your CV first:"
            )
            await message.answer(msg, reply_markup=has_cv_keyboard(lang))
            return
        wait = await message.answer(
            "⏳ در حال ارزیابی رزومه، لطفاً تا پایان تولید صبر کنید و در این مدت پیامی ارسال نکنید..."
            if lang == "fa"
            else "⏳ Evaluating your CV, please wait until it finishes and do not send messages..."
        )
        await _send_score_card(db, mem, wait, edit=True)


@dp.message(Command("improve"))
async def cmd_improve(message: Message) -> None:
    user_id = str(message.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
        lang = mem.lang
        if not _user_has_cv(bank):
            update_working_state(mem, step="ask_has_cv")
            await db.commit()
            msg = "📄 ابتدا رزومه خود را آپلود کنید یا بسازید:" if lang == "fa" else "📄 Please upload or build your CV first:"
            await message.answer(msg, reply_markup=has_cv_keyboard(lang))
            return
        personalized = [_humanize_gap_question(q, lang) for q in (mem.pending_fields or [])[:3]]
        if not personalized:
            personalized = (
                [
                    "در قوی‌ترین پروژه خود دقیقاً چه بخشی را پیاده‌سازی کردید و نتیجه چه بود؟",
                    "موضوع پایان‌نامه یا پروژه نهایی شما و دستاورد اصلی آن چیست؟",
                    "در دروس تخصصی مرتبط با رشته هدف، بهترین نمرات شما کدام‌ها بودند؟",
                ]
                if lang == "fa"
                else [
                    "In your strongest project, what did you personally build and what was the outcome?",
                    "What was your thesis or capstone project and its main result?",
                    "Which core courses relevant to your target degree did you score highest in?",
                ]
            )
        generic = (
            [
                "آیا مقاله علمی، گزارش فنی یا پروژه متن‌باز دیگری دارید که در رزومه نباشد؟",
                "آیا جایزه، رتبه مسابقه یا گواهینامه تخصصی مهم دیگری دارید؟",
                "آیا کار داوطلبانه، نمره زبان جدید یا نکته دیگری هست که بخواهید به رزومه اضافه شود؟",
            ]
            if lang == "fa"
            else [
                "Do you have any other papers, technical reports, or open-source projects not in your CV?",
                "Do you have any other awards, competition ranks, or certificates to add?",
                "Any volunteer work, updated language score, or anything else you want to add?",
            ]
        )
        mem.pending_fields = [*personalized, *generic]
        update_working_state(mem, step="awaiting_cv_improvements", turn_summary=f"q_total={len(mem.pending_fields)}")
        await db.commit()
        await _ask_next_improve_question(db, mem, message, edit=False)


@dp.message(Command("status"))
async def cmd_status(message: Message) -> None:
    user_id = str(message.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
        has_cv = _user_has_cv(bank)
        lang = mem.lang
    uni = mem.target_university or ("تنظیم نشده" if lang == "fa" else "Not set")
    prog = ", ".join(mem.target_degrees or []) or ("تنظیم نشده" if lang == "fa" else "Not set")
    if lang == "fa":
        txt = (
            f"📊 <b>وضعیت پروفایل شما</b>\n"
            f"• <b>دانشگاه هدف:</b> {html.escape(uni)}\n"
            f"• <b>رشته هدف:</b> {html.escape(prog)}\n"
            f"• <b>رزومه (CV):</b> {'✅ ثبت شده' if has_cv else '❌ ثبت نشده'}\n"
            f"• <b>SOP:</b> {'✅ پیش‌نویس شده' if bank.sop_themes_summary else '⏳ هنوز ساخته نشده'}"
        )
    else:
        txt = (
            f"📊 <b>Your Profile Status</b>\n"
            f"• <b>Target University:</b> {html.escape(uni)}\n"
            f"• <b>Target Programme:</b> {html.escape(prog)}\n"
            f"• <b>CV:</b> {'✅ Loaded' if has_cv else '❌ Not uploaded'}\n"
            f"• <b>SOP:</b> {'✅ Drafted' if bank.sop_themes_summary else '⏳ Not drafted yet'}"
        )
    await message.answer(txt, reply_markup=main_menu_keyboard(lang))


@dp.message(Command("lang"))
async def cmd_lang(message: Message) -> None:
    await message.answer(t("welcome", "en"), reply_markup=language_keyboard())


@dp.message(Command("new_cv"))
async def cmd_new_cv(message: Message) -> None:
    user_id = str(message.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        update_working_state(mem, step="ask_has_cv")
        await db.commit()
        lang = mem.lang
    await message.answer(t("ask_has_cv", lang), reply_markup=has_cv_keyboard(lang))


@dp.message(Command("new_sop"))
async def cmd_new_sop(message: Message) -> None:
    user_id = str(message.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
        lang = mem.lang
        if not _user_has_cv(bank):
            _set_user_rule_kv(mem, "pending_intent", "sop")
            update_working_state(mem, step="ask_has_cv")
            await db.commit()
            msg = (
                "📄 برای نگارش <b>انگیزه‌نامه (SOP)</b> ابتدا به رزومه شما نیاز داریم! لطفاً رزومه را آپلود کنید یا از صفر بسازید:"
                if lang == "fa"
                else "📄 To draft a <b>Statement of Purpose (SOP)</b>, we need your CV first! Please upload your CV or build one from scratch:"
            )
            await message.answer(msg, reply_markup=has_cv_keyboard(lang))
            return
        upsert_fact_slice(mem, "sop_inputs", SOPInputs())
        _set_user_rule_kv(mem, "pending_intent", None)
        update_working_state(mem, step="awaiting_sop_question")
        await db.commit()
        txt = t("ask_sop_question", lang, projects=_format_sop_projects_hint(bank, lang))
    await message.answer(txt, reply_markup=sop_step_keyboard(lang, "question"))


@dp.message(Command("new_rec"))
async def cmd_new_rec(message: Message) -> None:
    user_id = str(message.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
        lang = mem.lang
        if not _user_has_cv(bank):
            _set_user_rule_kv(mem, "pending_intent", "rec")
            update_working_state(mem, step="ask_has_cv")
            await db.commit()
            msg = (
                "📄 برای نگارش <b>توصیه‌نامه</b> ابتدا به رزومه شما نیاز داریم! لطفاً رزومه را آپلود کنید یا از صفر بسازید:"
                if lang == "fa"
                else "📄 To draft a <b>Recommendation Letter</b>, we need your CV first! Please upload your CV or build one from scratch:"
            )
            await message.answer(msg, reply_markup=has_cv_keyboard(lang))
            return
        raw_uni = bank.education[0].university if bank.education else ""
        home_uni = _extract_clean_uni(raw_uni) if raw_uni else ""
        bank.rec_inputs = RecommendationInputs()
        upsert_fact_slice(mem, "rec_inputs", bank.rec_inputs)
        _set_user_rule_kv(mem, "rec_keep_typed", None)
        _set_user_rule_kv(mem, "pending_intent", None)
        update_working_state(mem, step="awaiting_rec_uni")
        await db.commit()
    if home_uni:
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"🏛️ {home_uni[:50]}", callback_data="rec:use_cv_uni")]])
        await message.answer(t("ask_rec_uni_cv", lang, uni=html.escape(home_uni)), reply_markup=kb)
    else:
        await message.answer(t("ask_rec_uni", lang))


def degree_level_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("btn_deg_bsc", lang), callback_data="deg_lvl:BSc")],
            [InlineKeyboardButton(text=t("btn_deg_msc", lang), callback_data="deg_lvl:MSc")],
            [InlineKeyboardButton(text=t("btn_deg_phd", lang), callback_data="deg_lvl:PhD")],
        ]
    )


@dp.callback_query(F.data.startswith("lang:"))
async def cb_set_lang(callback: CallbackQuery) -> None:
    await callback.answer()
    lang = callback.data.split(":", 1)[1]
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        mem.lang = lang
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
        has_cv = _user_has_cv(bank)
        update_working_state(mem, step="menu", turn_summary=f"Selected lang={lang}")
        await db.commit()

    await callback.message.edit_text(f"{t('lang_set', lang)}\n\n{_menu_text(lang, has_cv)}", reply_markup=main_menu_keyboard(lang))


@dp.callback_query(F.data == "flow:lang")
async def cb_switch_lang(callback: CallbackQuery) -> None:
    await callback.answer()
    await callback.message.edit_text(t("welcome", "en"), reply_markup=language_keyboard())


@dp.callback_query(F.data == "flow:setup")
async def cb_start_setup(callback: CallbackQuery) -> None:
    await callback.answer()
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        update_working_state(mem, step="awaiting_degree_level")
        await db.commit()
        lang = mem.lang
    await callback.message.edit_text(t("ask_degree_level", lang), reply_markup=degree_level_keyboard(lang))


@dp.callback_query(F.data == "flow:new_cv")
async def cb_start_new_cv(callback: CallbackQuery) -> None:
    await callback.answer()
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        update_working_state(mem, step="ask_has_cv")
        await db.commit()
        lang = mem.lang
    await callback.message.edit_text(t("ask_has_cv", lang), reply_markup=has_cv_keyboard(lang))


@dp.callback_query(F.data.startswith("deg_lvl:"))
async def cb_set_degree_level(callback: CallbackQuery) -> None:
    await callback.answer()
    lvl = callback.data.split(":", 1)[1]
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        mem.user_rules = [r for r in (mem.user_rules or []) if not r.startswith("target_level=")] + [f"target_level={lvl}"]
        update_working_state(mem, step="awaiting_country", turn_summary=f"Level={lvl}")
        await db.commit()
        lang = mem.lang

    await callback.message.edit_text(t("ask_country", lang))


async def _run_programme_research_and_continue(
    db: AsyncSession,
    mem: UserMemory,
    target_msg: Message,
    focus_topic: str = "",
    edit: bool = False,
) -> None:
    lang = mem.lang
    chosen = (mem.target_degrees or ["MSc Computer Science"])[0]
    if focus_topic:
        mem.user_rules = [r for r in (mem.user_rules or []) if not r.startswith("focus_topic=")] + [f"focus_topic={focus_topic}"]
    update_working_state(mem, step="ask_has_cv", turn_summary=f"Program={chosen}")
    await db.commit()

    wait_txt = t("researching", lang, university=mem.target_university)
    status_msg = await (target_msg.edit_text(wait_txt) if edit else target_msg.answer(wait_txt))
    uni = await research_university_profile(
        db,
        mem.target_country or "EU",
        mem.target_university,
        [chosen],
        focus_topic=focus_topic,
    )

    lines = [f"🎓 <b>{html.escape(chosen)}</b>"]
    if focus_topic:
        lines.append(f"🔬 <b>{html.escape(focus_topic)}</b>")
    if uni.labs:
        lines.append(f"• <b>{len(uni.labs)}</b> " + ("آزمایشگاه و مقاله" if lang == "fa" else "labs & papers"))
    if uni.professors:
        lines.append(f"• <b>{len(uni.professors)}</b> " + ("استاد و پژوهشگر" if lang == "fa" else "professors"))
    hdr = uni.header_details if isinstance(uni.header_details, dict) else {}
    req_items = [*(hdr.get("cv_requirements") or [])[:2], *(hdr.get("sop_requirements") or [])[:2], *(hdr.get("admission_requirements") or [])[:2]]
    if req_items:
        req_lbl = "📋 <b>شرایط و نیازمندی‌های برنامه (CV / SOP / پذیرش):</b>" if lang == "fa" else "📋 <b>Programme Requirements (CV / SOP / Admission):</b>"
        lines.append(req_lbl)
        for item in req_items[:4]:
            lines.append(f"  • {html.escape(str(item)[:140])}")

    await status_msg.edit_text(
        "\n".join(lines) + "\n\n" + t("ask_has_cv", lang),
        reply_markup=has_cv_keyboard(lang),
    )


@dp.callback_query(F.data.startswith("prog:"))
async def cb_pick_program(callback: CallbackQuery) -> None:
    await callback.answer()
    idx = int(callback.data.split(":", 1)[1])
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        lang = mem.lang
        candidates = list(mem.target_degrees or [])
        chosen = candidates[idx] if 0 <= idx < len(candidates) else (candidates[0] if candidates else "MSc Computer Science")
        mem.target_degrees = [chosen]
        update_working_state(mem, step="awaiting_research_focus", turn_summary=f"Program={chosen}")
        await db.commit()

    await callback.message.edit_text(
        t("ask_research_focus", lang, program=html.escape(chosen)),
        reply_markup=skip_keyboard(lang, "focus:skip"),
    )


@dp.callback_query(F.data == "focus:skip")
async def cb_skip_research_focus(callback: CallbackQuery) -> None:
    await callback.answer("⏳ Please wait...", show_alert=False)
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        await _run_programme_research_and_continue(db, mem, callback.message, focus_topic="", edit=True)


@dp.callback_query(F.data.startswith("cv_flow:"))
async def cb_cv_flow(callback: CallbackQuery) -> None:
    await callback.answer()
    choice = callback.data.split(":", 1)[1]
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        lang = mem.lang
        if choice == "upload":
            update_working_state(mem, step="awaiting_cv_file")
            await db.commit()
            await callback.message.edit_text("📄 Send your CV (PDF or DOCX)." if lang == "en" else "📄 فایل رزومه (PDF یا DOCX) را ارسال کنید.")
        else:
            update_working_state(mem, step="awaiting_scratch_identity")
            await db.commit()
            await callback.message.edit_text(t("ask_scratch_identity", lang))


@dp.callback_query(F.data == "scratch:skip_projects")
async def cb_scratch_skip_projects(callback: CallbackQuery) -> None:
    await callback.answer()
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        lang = mem.lang
        update_working_state(mem, step="awaiting_ta", turn_summary="ScratchProjects=Skipped")
        await db.commit()
        await callback.message.edit_text(t("ask_ta", lang), reply_markup=yes_no_keyboard(lang, "ta"))


@dp.callback_query(F.data.startswith("ta:"))
async def cb_ta_branch(callback: CallbackQuery) -> None:
    await callback.answer()
    ans = callback.data.split(":", 1)[1] == "yes"
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
        bank.ta_experience.has_ta = ans
        if not ans:
            bank.ta_experience.entries = []
        upsert_fact_slice(mem, "ta_experience", bank.ta_experience)
        lang = mem.lang
        if ans:
            update_working_state(mem, step="awaiting_ta_details", turn_summary="TA=True")
            await db.commit()
            await callback.message.edit_text(t("ask_ta_details", lang))
        else:
            update_working_state(mem, step="awaiting_volunteer", turn_summary="TA=False")
            await db.commit()
            await callback.message.edit_text(t("ask_volunteer", lang), reply_markup=yes_no_keyboard(lang, "vol"))


@dp.callback_query(F.data.startswith("vol:"))
async def cb_volunteer_branch(callback: CallbackQuery) -> None:
    await callback.answer()
    ans = callback.data.split(":", 1)[1] == "yes"
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
        bank.volunteer_work.has_volunteer = ans
        if not ans:
            bank.volunteer_work.entries = []
        upsert_fact_slice(mem, "volunteer_work", bank.volunteer_work)
        lang = mem.lang
        if ans:
            update_working_state(mem, step="awaiting_vol_details", turn_summary="Volunteer=True")
            await db.commit()
            await callback.message.edit_text(t("ask_volunteer_details", lang))
        elif not (bank.education and bank.education[0].gpa) or not bank.identity.github or not bank.identity.phone:
            update_working_state(mem, step="awaiting_gpa_links", turn_summary="Volunteer=False")
            await db.commit()
            await callback.message.edit_text(t("ask_gpa_links", lang), reply_markup=skip_keyboard(lang, "skip:gaps"))
        else:
            await _send_score_card(db, mem, callback.message, edit=True)


@dp.callback_query(F.data == "skip:gaps")
async def cb_skip_gaps(callback: CallbackQuery) -> None:
    await callback.answer("⏳ Please wait...", show_alert=False)
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        await callback.message.edit_text(
            "⏳ در حال ارزیابی رزومه، لطفاً تا پایان تولید صبر کنید و در این مدت پیامی ارسال نکنید..."
            if mem.lang == "fa"
            else "⏳ Evaluating your CV, please wait until it finishes and do not send messages..."
        )
        await _send_score_card(db, mem, callback.message, edit=True)


def _humanize_gap_question(item: str, lang: str) -> str:
    """Translate internal gap identifiers into concrete applicant-facing questions."""
    mapping_fa = {
        "gpa_and_rank": "معدل کل (GPA) و رتبه یا جایگاه شما در دوره کارشناسی چیست و چند دانشجو در ورودی شما بودند؟",
        "public_links": "آدرس گیت‌هاب، لینکدین یا گوگل اسکالر شما چیست؟ (در صورت نداشتن، «ندارم» بنویسید)",
        "ask_ta": "آیا سابقه دستیار آموزشی (TA) داشته‌اید؟ نام درس، ترم و استاد را بنویسید.",
        "ask_volunteer": "آیا فعالیت داوطلبانه، انجمن علمی یا منتورشیپ داشته‌اید؟ جزئیات را بنویسید.",
        "projects": "در قوی‌ترین پروژه یا پایان‌نامه خود دقیقاً چه چیزی ساختید و نتیجه یا متریک آن چه بود؟",
        "cv_layout": "آیا نکته یا دستاورد خاصی هست که بخواهید به نسخه نهایی رزومه اضافه شود؟",
    }
    mapping_en = {
        "gpa_and_rank": "What was your cumulative GPA, grading scale, and approximate rank/cohort size?",
        "public_links": "What are your GitHub, LinkedIn, or Google Scholar links? (or reply 'none')",
        "ask_ta": "Have you served as a Teaching Assistant? Share the course, term, and instructor.",
        "ask_volunteer": "Any volunteer, club, or mentoring experience you want included in your CV?",
        "projects": "In your strongest project or thesis, what did you personally build and what was the outcome?",
        "cv_layout": "Any additional detail or metric you want highlighted in your optimized CV?",
    }
    key = (item or "").strip()
    return mapping_fa.get(key, key) if lang == "fa" else mapping_en.get(key, key)


async def _ask_next_improve_question(db: AsyncSession, mem: UserMemory, target_msg: Message, edit: bool = False) -> None:
    lang = mem.lang
    qs = list(mem.pending_fields or [])
    if qs:
        total = 4
        for s in reversed(mem.turn_summaries or []):
            if s.startswith("q_total="):
                total = int(s.split("=", 1)[1])
                break
        total = max(total, len(qs))
        idx = total - len(qs) + 1
        q = _humanize_gap_question(qs[0], lang)
        text = t("ask_improve_cv", lang, idx=idx, total=total, question=q)
        update_working_state(mem, step="awaiting_cv_improvements")
        await db.commit()
        kb = skip_keyboard(lang, "improve:skip") if len(qs) <= 3 else improve_q_keyboard(lang)
    else:
        text = t("ask_improve_extra", lang)
        update_working_state(mem, step="awaiting_cv_extra")
        await db.commit()
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t("btn_skip", lang), callback_data="improve:done")]])

    if edit:
        await target_msg.edit_text(text, reply_markup=kb)
    else:
        await target_msg.answer(text, reply_markup=kb)


@dp.callback_query(F.data == "flow:improve_cv")
async def cb_improve_cv(callback: CallbackQuery) -> None:
    await callback.answer()
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        lang = mem.lang
        personalized = [_humanize_gap_question(q, lang) for q in (mem.pending_fields or [])[:3]]
        if not personalized:
            personalized = (
                [
                    "در قوی‌ترین پروژه خود دقیقاً چه بخشی را پیاده‌سازی کردید و نتیجه چه بود؟",
                    "موضوع پایان‌نامه یا پروژه نهایی شما و دستاورد اصلی آن چیست؟",
                    "در دروس تخصصی مرتبط با رشته هدف، بهترین نمرات شما کدام‌ها بودند؟",
                ]
                if lang == "fa"
                else [
                    "In your strongest project, what did you personally build and what was the outcome?",
                    "What was your thesis or capstone project and its main result?",
                    "Which core courses relevant to your target degree did you score highest in?",
                ]
            )
        generic = (
            [
                "آیا مقاله علمی، گزارش فنی یا پروژه متن‌باز دیگری دارید که در رزومه نباشد؟",
                "آیا جایزه، رتبه مسابقه یا گواهینامه تخصصی مهم دیگری دارید؟",
                "آیا کار داوطلبانه، نمره زبان جدید یا نکته دیگری هست که بخواهید به رزومه اضافه شود؟",
            ]
            if lang == "fa"
            else [
                "Do you have any other papers, technical reports, or open-source projects not in your CV?",
                "Do you have any other awards, competition ranks, or certificates to add?",
                "Any volunteer work, updated language score, or anything else you want to add?",
            ]
        )
        mem.pending_fields = [*personalized, *generic]
        update_working_state(mem, step="awaiting_cv_improvements", turn_summary=f"q_total={len(mem.pending_fields)}")
        await db.commit()
        await _ask_next_improve_question(db, mem, callback.message, edit=False)


@dp.callback_query(F.data == "improve:skip")
async def cb_improve_skip(callback: CallbackQuery) -> None:
    await callback.answer()
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        qs = list(mem.pending_fields or [])
        if qs:
            qs.pop(0)
            mem.pending_fields = qs
        await _ask_next_improve_question(db, mem, callback.message, edit=True)


def _ai_suggest_keyboard(lang: str) -> InlineKeyboardMarkup:
    if lang == "fa":
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="✅ استفاده", callback_data="ai_suggest:use"),
                    InlineKeyboardButton(text="✏️ ویرایش", callback_data="ai_suggest:edit"),
                    InlineKeyboardButton(text="⏭️ رد کردن", callback_data="ai_suggest:skip"),
                ]
            ]
        )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Use", callback_data="ai_suggest:use"),
                InlineKeyboardButton(text="✏️ Edit", callback_data="ai_suggest:edit"),
                InlineKeyboardButton(text="⏭️ Skip", callback_data="ai_suggest:skip"),
            ]
        ]
    )


def _find_cv_evidence_snippet(raw_cv_text: str, question: str) -> str:
    """Return the first CV line sharing meaningful keywords with the question, if any."""
    stop = {"what", "which", "your", "with", "that", "this", "from", "have", "about", "were", "the", "and", "for"}
    kws = [w.lower() for w in re.findall(r"[A-Za-z0-9_+-]{4,}", question or "") if w.lower() not in stop]
    for line in (raw_cv_text or "").splitlines():
        clean = line.strip()
        if len(clean) < 12 or clean.startswith("[Q]"):
            continue
        low = clean.lower()
        if any(k in low for k in kws):
            return clean[:180]
    return ""


@dp.callback_query(F.data == "improve:ai_fill")
async def cb_improve_ai_fill(callback: CallbackQuery) -> None:
    await callback.answer("⏳ Drafting...", show_alert=False)
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        lang = mem.lang
        qs = list(mem.pending_fields or [])
        current_q = qs[0] if qs else "CV detail"
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})

        await callback.message.edit_text("⏳ در حال نگارش پیشنهاد منطقی و طبیعی..." if lang == "fa" else "⏳ Drafting suggestion from your CV...")

        from pydantic_ai import Agent
        from app.core.cost_control import cost_tracker
        from app.prompts.skills.humanizer_sepia import HUMANIZER_SEPIA_RULES

        try:
            cost_tracker.check_budget(user_id)
            agent = Agent(
                settings.llm_default_model,
                system_prompt=(
                    f"Write a concise (1-2 sentence), realistic, understated, human-sounding English answer to the CV question, "
                    f"grounded strictly in the applicant's existing CV facts (clarify the architecture, tools, or verification method actually used). "
                    f"If the CV lacks evidence for the question, briefly state only what IS in the CV without inventing metrics. Follow:\n{HUMANIZER_SEPIA_RULES}"
                ),
            )
            res = await agent.run(f"Question: {current_q}\nExisting CV:\n{bank.raw_cv_text}")
            u = res.usage
            cost_tracker.record_usage(user_id, settings.llm_default_model, u.input_tokens or 0, u.output_tokens or 0)
            ai_ans = str(res.output).strip()
            if not ai_ans:
                raise RuntimeError("Empty AI response")
        except Exception:
            retry_kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="🔄 تلاش مجدد" if lang == "fa" else "🔄 Retry AI",
                            callback_data="improve:ai_fill",
                        ),
                        InlineKeyboardButton(
                            text="⏭️ رد کردن" if lang == "fa" else "⏭️ Skip",
                            callback_data="improve:skip",
                        ),
                    ]
                ]
            )
            err_msg = (
                f"⚠️ دریافت پیشنهاد از مدل ناموفق بود. می‌توانید دوباره تلاش کنید یا پاسخ خود را مستقیماً تایپ و ارسال کنید.\n\n❓ <b>{html.escape(current_q)}</b>"
                if lang == "fa"
                else f"⚠️ Could not generate an AI suggestion right now. You can retry below or type and send your own answer.\n\n❓ <b>{html.escape(current_q)}</b>"
            )
            await callback.message.edit_text(err_msg, reply_markup=retry_kb)
            return

        _set_user_rule_kv(
            mem,
            "pending_ai_fill",
            json.dumps({"kind": "improve", "step": current_q, "text": ai_ans}, ensure_ascii=False),
        )
        await db.commit()
        evidence = _find_cv_evidence_snippet(bank.raw_cv_text, current_q)
        if lang == "fa":
            ev_line = f"\n📌 <i>خط مرتبط در رزومه:</i> «{html.escape(evidence)}»" if evidence else "\n⚠️ <i>شواهد مستقیم در رزومه یافت نشد؛ قبل از تایید بررسی یا ویرایش کنید.</i>"
            preview = f"🤖 <b>متن پیشنهادی برای رزومه:</b>\n\n«{html.escape(ai_ans)}»{ev_line}\n\nلطفاً یکی از گزینه‌ها را انتخاب کنید:"
        else:
            ev_line = f"\n📌 <i>From your CV:</i> “{html.escape(evidence)}”" if evidence else "\n⚠️ <i>No direct CV match found; please verify or edit before confirming.</i>"
            preview = f"🤖 <b>Proposed CV wording:</b>\n\n“{html.escape(ai_ans)}”{ev_line}\n\nPlease confirm how to proceed:"
        await callback.message.edit_text(preview, reply_markup=_ai_suggest_keyboard(lang))


async def _get_uni_cv_requirements(db: AsyncSession, mem: UserMemory) -> list[str]:
    if not mem.target_university:
        return []
    key = make_cache_key(mem.target_country or "EU", mem.target_university, mem.target_degrees or [])
    uk = (await db.execute(select(UniversityKnowledge).where(UniversityKnowledge.cache_key == key))).scalar_one_or_none()
    if not uk:
        return []
    hdr = uk.header_details if isinstance(uk.header_details, dict) else {}
    reqs = [
        *(hdr.get("cv_requirements") or []),
        *(hdr.get("admission_requirements") or []),
        *(uk.priorities or []),
    ]
    if uk.courses:
        reqs.append("Target Courses: " + ", ".join(str(c) for c in uk.courses[:5]))
    if uk.labs:
        reqs.append("Target Labs/Topics: " + ", ".join(str(l) for l in uk.labs[:4]))
    return reqs[:10]


@dp.callback_query(F.data == "improve:done")
async def cb_improve_done(callback: CallbackQuery) -> None:
    await callback.answer("⏳ Please wait...", show_alert=False)
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        lang = mem.lang
        await callback.message.edit_text(
            "⏳ در حال بهینه‌سازی رزومه و محاسبه امتیاز جدید، لطفاً تا پایان تولید صبر کنید و در این مدت پیامی ارسال نکنید..."
            if lang == "fa"
            else "⏳ Optimizing CV & recalculating score, please wait until it finishes and do not send messages..."
        )
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
        qa_notes = "\n\n".join(
            f"[Q]: {item.get('q', '')}\n[A]: {item.get('a', '')}" for item in bank.improvement_qa if item.get("a")
        )
        all_notes = qa_notes or "\n".join(
            line for line in bank.raw_cv_text.splitlines() if line.startswith("[Q]:") or line.startswith("[A")
        )
        changes_made: list[str] = []
        if all_notes:
            try:
                uni_reqs = await _get_uni_cv_requirements(db, mem)
                bank, changes_made = await apply_cv_improvements(
                    bank,
                    all_notes,
                    user_id,
                    target_uni=mem.target_university,
                    target_degrees=mem.target_degrees,
                    lang=lang,
                    uni_requirements=uni_reqs,
                )
                mem.fact_bank = bank.model_dump()
            except Exception as exc:
                logger.exception("apply_cv_improvements failed in improve:done")
        await _send_score_card(db, mem, callback.message, edit=True, is_improved=True, changes_made=changes_made)


def _format_sop_projects_hint(bank: VerifiedFactBank, lang: str) -> str:
    titles = [p.title for p in (bank.projects or []) if p.title][:3]
    titles += [r.role for r in (bank.research_experience or []) if r.role][:2]
    if not titles:
        return ""
    lbl = "پروژه‌های شما:" if lang == "fa" else "Your CV projects:"
    return f"\n\n📌 <b>{lbl}</b> " + ", ".join(html.escape(t_item) for t_item in titles[:4])


async def _build_sop_uni_context(db: AsyncSession, mem: UserMemory, lang: str) -> str:
    if not mem.target_university:
        return "• (No target university profile cached yet)" if lang == "en" else "• (اطلاعات دانشگاه هدف هنوز ثبت نشده است)"
    cache_key = make_cache_key(mem.target_country or "", mem.target_university, mem.target_degrees or [])
    uk = (await db.execute(select(UniversityKnowledge).where(UniversityKnowledge.cache_key == cache_key))).scalar_one_or_none()
    if not uk:
        return f"• {html.escape(mem.target_university)} ({html.escape(', '.join(mem.target_degrees or []))})"
    lines: list[str] = []
    if uk.courses:
        c_lbl = "📚 <b>دروس مرتبط:</b>" if lang == "fa" else "📚 <b>Courses:</b>"
        lines.append(f"{c_lbl} " + ", ".join(html.escape(c) for c in uk.courses[:5]))
    if uk.labs or uk.priorities:
        l_lbl = "🔬 <b>آزمایشگاه‌ها و اولویت‌ها:</b>" if lang == "fa" else "🔬 <b>Labs &amp; Priorities:</b>"
        items = (uk.labs or [])[:3] + (uk.priorities or [])[:3]
        lines.append(f"{l_lbl} " + ", ".join(html.escape(x) for x in dict.fromkeys(items)))
    hdr = uk.header_details if isinstance(uk.header_details, dict) else {}
    sop_reqs = hdr.get("sop_requirements") or []
    if sop_reqs:
        r_lbl = "📋 <b>نیازمندی‌های SOP این برنامه:</b>" if lang == "fa" else "📋 <b>Programme SOP Requirements:</b>"
        lines.append(f"{r_lbl}\n  • " + "\n  • ".join(html.escape(str(r)[:140]) for r in sop_reqs[:3]))
    if uk.professors:
        p_lbl = "👨‍🏫 <b>اساتید:</b>" if lang == "fa" else "👨‍🏫 <b>Professors:</b>"
        prof_strs = []
        for p in uk.professors[:5]:
            if isinstance(p, dict):
                nm = html.escape(p.get("name", ""))
                tp = html.escape((p.get("topic") or p.get("research") or "")[:45])
                if nm:
                    prof_strs.append(f"{nm} ({tp})" if tp else nm)
            elif isinstance(p, str) and p:
                prof_strs.append(html.escape(p))
        if prof_strs:
            lines.append(f"{p_lbl}\n  • " + "\n  • ".join(prof_strs))
    return "\n".join(lines) if lines else f"• {html.escape(mem.target_university)}"


_SOP_GOAL_PRESETS: list[tuple[str, str, str]] = [
    (
        "کسب جایگاه رهبری/مدیریتی در یک شرکت برتر",
        "Obtain a leadership position in a top company",
        "Obtain a leadership position in a top company in the field.",
    ),
    (
        "تدریس در دانشگاه و الهام‌بخشی به نسل بعدی",
        "Teach at university & inspire next generation",
        "Teach at the university level and inspire the next generation of professionals.",
    ),
    (
        "توسعه راه‌حل‌های نوآورانه برای مسائل واقعی",
        "Develop innovative solutions to real-world problems",
        "Develop and implement innovative solutions to real-world problems in the field.",
    ),
    (
        "مشارکت در تدوین سیاست‌ها و رویه‌های تاثیرگذار اجتماعی",
        "Contribute to policies with positive social impact",
        "Contribute to the development of policies or practices that have a positive impact on society.",
    ),
    (
        "راه‌اندازی شرکت مشاوره یا کسب‌وکار کارآفرینانه",
        "Establish a consulting or entrepreneurial venture",
        "Establish a successful consulting or entrepreneurial venture in the field.",
    ),
    (
        "اخذ دکتری و تبدیل شدن به متخصص مرجع حوزه",
        "Earn a doctoral degree & become subject expert",
        "Earn a doctoral degree and become a subject matter expert in the field.",
    ),
    (
        "انتشار پژوهش در ژورنال‌های معتبر و کنفرانس‌ها",
        "Publish research in high-impact journals & conferences",
        "Publish research in high-impact academic journals and present at conferences.",
    ),
    (
        "فعالیت تخصصی در سازمان‌های غیرانتفاعی یا دولتی",
        "Work for a non-profit or governmental organization",
        "Use expertise in the field to work for a non-profit or governmental organization.",
    ),
]

_SOP_QUALITY_PRESETS: list[tuple[str, str, str]] = [
    (
        "اساتید مجرب، فارغ‌التحصیلان و امکانات پژوهشی",
        "Expert faculty, alumni & research facilities",
        "Expert faculty, alumni, and research facilities",
    ),
    ("برنامه درسی (Curriculum) عالی", "Excellent curriculum", "Excellent curriculum"),
    ("تنوع بالای دروس اختیاری", "Wide range of optional courses", "Wide range of optional courses"),
    ("برنامه Co-Op و کارآموزی", "Co-Op program", "Co-Op program"),
    ("اعتبار و شهرت بالای دانشگاه", "Well reputed college/university", "Well-reputed college/university"),
    ("فرصت‌های بورسیه و فاند", "Scholarship opportunities", "Scholarship opportunities"),
    ("حمایت از دانشجویان بین‌المللی", "Support for international students", "Support for international students"),
    ("حمایت از کاریابی و اشتغال", "Support for placements", "Support for placements"),
    (
        "انجمن‌های دانشجویی هم‌راستا با علایق من",
        "Campus student organizations aligned with interests",
        "Campus student organizations that align with my interests",
    ),
]


def sop_step_keyboard(lang: str, step_tag: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("btn_ai_fill", lang), callback_data=f"sop:ai_fill:{step_tag}")],
            [InlineKeyboardButton(text=t("btn_skip", lang), callback_data=f"sop:skip_{step_tag}")],
        ]
    )


def _sop_fit_keyboard(lang: str, selected: list[int] | None = None) -> InlineKeyboardMarkup:
    sel = set(selected or [])
    rows: list[list[InlineKeyboardButton]] = []
    for idx, (fa_lbl, en_lbl, _) in enumerate(_SOP_QUALITY_PRESETS):
        mark = "✅ " if idx in sel else "▫️ "
        lbl = fa_lbl if lang == "fa" else en_lbl
        rows.append([InlineKeyboardButton(text=f"{mark}{lbl}", callback_data=f"sop_qual:toggle:{idx}")])
    if sel:
        confirm_lbl = f"✅ تایید ({len(sel)}/۵) و ادامه" if lang == "fa" else f"✅ Confirm ({len(sel)}/5) & Continue"
        rows.append([InlineKeyboardButton(text=confirm_lbl, callback_data="sop_qual:done")])
    rows.append([InlineKeyboardButton(text=t("btn_ai_fill", lang), callback_data="sop:ai_fill:fit")])
    rows.append([InlineKeyboardButton(text=t("btn_skip", lang), callback_data="sop:skip_fit")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _sop_goal_keyboard(lang: str) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for idx, (fa_lbl, en_lbl, _) in enumerate(_SOP_GOAL_PRESETS):
        lbl = fa_lbl if lang == "fa" else en_lbl
        rows.append([InlineKeyboardButton(text=f"🎯 {lbl}", callback_data=f"sop_goal:pick:{idx}")])
    rows.append([InlineKeyboardButton(text=t("btn_ai_fill", lang), callback_data="sop:ai_fill:goal")])
    rows.append([InlineKeyboardButton(text=t("btn_skip", lang), callback_data="sop:skip_goal")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


_INVALID_NAMES = {"academic cv", "curriculum vitae", "cv", "resume", "résumé"}


def _safe_applicant_name(full_name: str) -> str:
    cleaned = (full_name or "").strip()
    if cleaned.lower() in _INVALID_NAMES:
        return ""
    return cleaned


def _person_file_stem(full_name: str, fallback: str) -> str:
    """Build a clean, professional filename stem like 'Arvin_Zaheri' from the applicant's name."""
    cleaned = _safe_applicant_name(full_name)
    words = re.findall(r"[A-Za-z0-9]+", cleaned)
    if words:
        return "_".join(w.capitalize() if w.isalpha() and w.islower() else w for w in words[:4])[:60]
    return slugify(fallback) or "Applicant"


async def _advance_to_sop_proof(message: Message, db: AsyncSession, mem: UserMemory, lang: str, edit: bool = False) -> None:
    bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
    update_working_state(mem, step="awaiting_sop_proof")
    await db.commit()
    txt = t("ask_sop_proof", lang, projects=_format_sop_projects_hint(bank, lang))
    kb = sop_step_keyboard(lang, "proof")
    await (message.edit_text(txt, reply_markup=kb) if edit else message.answer(txt, reply_markup=kb))


async def _advance_to_sop_fit(message: Message, db: AsyncSession, mem: UserMemory, lang: str, edit: bool = False) -> None:
    _set_user_rule_kv(mem, "sop_qualities", "[]")
    update_working_state(mem, step="awaiting_sop_uni_fit")
    await db.commit()
    uni = mem.target_university or "target university"
    ctx_txt = await _build_sop_uni_context(db, mem, lang)
    txt = t("ask_sop_uni_fit", lang, university=uni, context=ctx_txt)
    kb = _sop_fit_keyboard(lang, [])
    await (message.edit_text(txt, reply_markup=kb) if edit else message.answer(txt, reply_markup=kb))


async def _advance_to_sop_goal(message: Message, db: AsyncSession, mem: UserMemory, lang: str, edit: bool = False) -> None:
    update_working_state(mem, step="awaiting_sop_goal")
    await db.commit()
    uni = mem.target_university or "target university"
    txt = t("ask_sop_goal", lang, university=uni)
    kb = _sop_goal_keyboard(lang)
    await (message.edit_text(txt, reply_markup=kb) if edit else message.answer(txt, reply_markup=kb))


async def _finalize_sop(message: Message, mem: UserMemory, db: AsyncSession, user_id: str, lang: str) -> None:
    bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
    status_msg = await message.answer(
        "✍️ Drafting humanized SOP... Please wait until generation finishes and do not send messages."
        if lang == "en"
        else "✍️ در حال نگارش SOP استاندارد... لطفاً تا پایان تولید صبر کنید و در این مدت پیامی ارسال نکنید."
    )
    ctx = build_prompt_context(
        mem,
        [
            "identity",
            "education",
            "ta_experience",
            "research_experience",
            "work_experience",
            "projects",
            "publications",
            "awards",
            "skills",
            "languages",
            "improvement_qa",
            "sop_inputs",
        ],
    )
    if bank.raw_cv_text:
        ctx += f"\nRAW_CV_EXCERPT:\n{bank.raw_cv_text[:2500]}"
    if mem.target_university:
        cache_key = make_cache_key(mem.target_country or "", mem.target_university, mem.target_degrees or [])
        uk = (await db.execute(select(UniversityKnowledge).where(UniversityKnowledge.cache_key == cache_key))).scalar_one_or_none()
        if uk:
            hdr = uk.header_details if isinstance(uk.header_details, dict) else {}
            ctx += f"\nTARGET_UNIVERSITY_CONTEXT:\n{json.dumps({'courses': (uk.courses or [])[:10], 'labs': (uk.labs or [])[:8], 'professors': (uk.professors or [])[:8], 'priorities': (uk.priorities or [])[:8], 'cv_requirements': hdr.get('cv_requirements', []), 'sop_requirements': hdr.get('sop_requirements', []), 'admission_requirements': hdr.get('admission_requirements', [])}, ensure_ascii=False)}"
    target_prog = ", ".join(mem.target_degrees or []) or "Graduate Program"
    ctx += f"\nTARGET_PROGRAMME: {target_prog}"
    applicant_name = _safe_applicant_name(bank.identity.full_name) or "Applicant"
    meta = {
        "name": applicant_name,
        "contact": " | ".join(x for x in [bank.identity.city_country, bank.identity.email, bank.identity.github] if x),
        "title": f"Statement of Purpose - {target_prog}",
        "recipient": f"Admissions Committee, {mem.target_university or 'Target University'}",
        "salutation": "Dear Admissions Committee,",
        "signoff": "Sincerely,",
        "signature": applicant_name,
    }
    try:
        doc_dict, plain, stats = await generate_sop_document(ctx, meta, user_id=user_id)
        upsert_fact_slice(mem, "sop_themes_summary", plain[:300])
        stem = _person_file_stem(bank.identity.full_name, user_id)
        await save_document_draft(db, user_id, "sop", doc_dict, extra={"stem": stem})
        update_working_state(mem, step="ready_to_render", turn_summary="Drafted SOP")
        await db.commit()
        draft_dir = _draft_output_dir(user_id)
        out_pdf = draft_dir / f"SOP_{stem}.pdf"
        out_docx = draft_dir / f"SOP_{stem}.docx"
        render_document_pdf(doc_dict, out_pdf)
        render_document_docx(doc_dict, out_docx)
        ok_parity, missing_parity = verify_docx_pdf_parity(
            out_docx, out_pdf, [applicant_name, mem.target_university or ""]
        )
        if not ok_parity:
            logger.warning("sop_export_parity_mismatch user=%s missing=%s", user_id, missing_parity)
        ready_msg = (
            f"✅ Statement of Purpose ready ({stats['total_words']} words)."
            if lang == "en"
            else f"✅ انگیزه‌نامه (SOP) آماده شد ({stats['total_words']} کلمه)."
        )
        await status_msg.edit_text(ready_msg)
        await message.answer_document(BufferedInputFile(out_pdf.read_bytes(), filename=out_pdf.name))
        await message.answer_document(
            BufferedInputFile(out_docx.read_bytes(), filename=out_docx.name),
            reply_markup=_doc_edit_keyboard(lang, "sop"),
        )
    except BudgetExceededError as exc:
        await status_msg.edit_text(str(exc))
    except Exception as exc:
        logger.exception("SOP generation failed")
        retry_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔄 تلاش مجدد" if lang == "fa" else "🔄 Retry SOP", callback_data="sop:retry_finalize")]
            ]
        )
        err_msg = (
            f"⚠️ نگارش SOP با خطا یا خروجی ناقص مواجه شد. پاسخ‌های شما حفظ شده‌اند؛ می‌توانید دوباره تلاش کنید:\n<code>{html.escape(str(exc))}</code>"
            if lang == "fa"
            else f"⚠️ SOP generation hit an error or empty draft. Your answers are saved; please retry:\n<code>{html.escape(str(exc))}</code>"
        )
        await status_msg.edit_text(err_msg, reply_markup=retry_kb)


@dp.callback_query(F.data == "sop:retry_finalize")
async def cb_sop_retry_finalize(callback: CallbackQuery) -> None:
    await callback.answer("⏳ Retrying...", show_alert=False)
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        await _finalize_sop(callback.message, mem, db, user_id, mem.lang)


@dp.callback_query(F.data == "flow:sop")
async def cb_start_sop(callback: CallbackQuery) -> None:
    await callback.answer()
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
        lang = mem.lang
        if not _user_has_cv(bank):
            _set_user_rule_kv(mem, "pending_intent", "sop")
            update_working_state(mem, step="ask_has_cv")
            await db.commit()
            msg = (
                "📄 برای نگارش <b>انگیزه‌نامه (SOP)</b> ابتدا به رزومه شما نیاز داریم! لطفاً رزومه را آپلود کنید یا از صفر بسازید:"
                if lang == "fa"
                else "📄 To draft a <b>Statement of Purpose (SOP)</b>, we need your CV first! Please upload your CV or build one from scratch:"
            )
            await callback.message.answer(msg, reply_markup=has_cv_keyboard(lang))
            return
        bank.sop_inputs = SOPInputs()
        upsert_fact_slice(mem, "sop_inputs", bank.sop_inputs)
        _set_user_rule_kv(mem, "pending_ai_fill", "")
        _set_user_rule_kv(mem, "sop_qualities", "[]")
        update_working_state(mem, step="awaiting_sop_question")
        await db.commit()
        txt = t("ask_sop_question", lang, projects=_format_sop_projects_hint(bank, lang))
    await callback.message.answer(txt, reply_markup=sop_step_keyboard(lang, "question"))


@dp.callback_query(F.data.startswith("sop:ai_fill:"))
async def cb_sop_ai_fill(callback: CallbackQuery) -> None:
    await callback.answer("⏳ Drafting...", show_alert=False)
    step_tag = callback.data.split(":", 2)[2]
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        lang = mem.lang
        await callback.message.edit_text(
            "🤖 Drafting a proposed answer from your CV & target profile..."
            if lang == "en"
            else "🤖 در حال آماده‌سازی پیشنهاد پاسخ بر اساس رزومه و دانشگاه هدف..."
        )
        uni_ctx = await _build_sop_uni_context(db, mem, lang)
        fact_summary = build_prompt_context(mem, ["identity", "education", "projects", "research_experience", "work_experience", "skills"])
        try:
            ai_ans = await draft_sop_step_ai_answer(
                step_tag=step_tag,
                fact_summary=fact_summary,
                target_uni=mem.target_university or "Target University",
                uni_context=uni_ctx,
                user_id=user_id,
                lang=lang,
            )
            if not ai_ans:
                raise RuntimeError("Empty AI response")
        except Exception:
            retry_kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="🔄 تلاش مجدد" if lang == "fa" else "🔄 Retry AI",
                            callback_data=f"sop:ai_fill:{step_tag}",
                        ),
                        InlineKeyboardButton(
                            text="⏭️ رد کردن" if lang == "fa" else "⏭️ Skip",
                            callback_data=f"sop:skip_{step_tag}",
                        ),
                    ]
                ]
            )
            err_msg = (
                "⚠️ دریافت پیشنهاد از مدل ناموفق بود. می‌توانید دوباره تلاش کنید یا پاسخ خود را مستقیماً تایپ و ارسال کنید."
                if lang == "fa"
                else "⚠️ Could not generate an AI suggestion right now. You can retry below or type and send your own answer."
            )
            await callback.message.edit_text(err_msg, reply_markup=retry_kb)
            return

        _set_user_rule_kv(
            mem,
            "pending_ai_fill",
            json.dumps({"kind": "sop", "step": step_tag, "text": ai_ans}, ensure_ascii=False),
        )
        await db.commit()
        preview = (
            f"🤖 <b>پاسخ پیشنهادی برای SOP:</b>\n\n«{html.escape(ai_ans)}»\n\nآیا از این متن استفاده شود؟"
            if lang == "fa"
            else f"🤖 <b>Proposed SOP wording:</b>\n\n“{html.escape(ai_ans)}”\n\nUse this wording or edit it?"
        )
        await callback.message.edit_text(preview, reply_markup=_ai_suggest_keyboard(lang))


@dp.callback_query(F.data.startswith("ai_suggest:"))
async def cb_ai_suggest_action(callback: CallbackQuery) -> None:
    await callback.answer()
    action = callback.data.split(":", 1)[1]
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        lang = mem.lang
        raw_prop = _get_user_rule_kv(mem, "pending_ai_fill")
        if not raw_prop:
            await callback.message.edit_text(
                "⚠️ پیشنهادی در انتظار تایید نیست." if lang == "fa" else "⚠️ No pending suggestion to confirm."
            )
            return
        try:
            prop = json.loads(raw_prop)
        except Exception:
            _set_user_rule_kv(mem, "pending_ai_fill", "")
            await db.commit()
            await callback.message.edit_text("⚠️ Invalid suggestion state.")
            return

        kind = prop.get("kind")
        step_tag = prop.get("step", "")
        proposed_text = prop.get("text", "")
        _set_user_rule_kv(mem, "pending_ai_fill", "")

        if action == "edit":
            await db.commit()
            edit_msg = (
                f"✏️ لطفاً متن نهایی خود را تایپ و ارسال کنید (می‌توانید متن زیر را کپی و ویرایش کنید):\n\n<code>{html.escape(proposed_text)}</code>"
                if lang == "fa"
                else f"✏️ Please type and send your preferred answer (you can copy and edit the draft below):\n\n<code>{html.escape(proposed_text)}</code>"
            )
            await callback.message.edit_text(edit_msg)
            return

        if action == "skip":
            if kind == "improve":
                qs = list(mem.pending_fields or [])
                if qs:
                    qs.pop(0)
                    mem.pending_fields = qs
                await db.commit()
                await _ask_next_improve_question(db, mem, callback.message, edit=True)
                return
            await db.commit()
            if step_tag == "question":
                await _advance_to_sop_proof(callback.message, db, mem, lang, edit=True)
            elif step_tag == "proof":
                await _advance_to_sop_fit(callback.message, db, mem, lang, edit=True)
            elif step_tag == "fit":
                await _advance_to_sop_goal(callback.message, db, mem, lang, edit=True)
            elif step_tag == "goal":
                await _finalize_sop(callback.message, mem, db, user_id, lang)
            return

        # action == "use"
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
        if kind == "improve":
            bank.improvement_qa.append({"q": _humanize_gap_question(step_tag, lang), "a": proposed_text})
            bank.raw_cv_text = f"{bank.raw_cv_text}\n[Q]: {step_tag}\n[A (confirmed)]: {proposed_text}".strip()
            mem.fact_bank = bank.model_dump()
            qs = list(mem.pending_fields or [])
            if qs:
                qs.pop(0)
                mem.pending_fields = qs
            await db.commit()
            await callback.message.edit_text(f"✅ {html.escape(proposed_text)}")
            await _ask_next_improve_question(db, mem, callback.message, edit=False)
            return

        if step_tag == "question":
            bank.sop_inputs.core_question = proposed_text
            upsert_fact_slice(mem, "sop_inputs", bank.sop_inputs)
            await db.commit()
            await callback.message.edit_text(f"✅ {html.escape(proposed_text)}")
            await _advance_to_sop_proof(callback.message, db, mem, lang, edit=False)
        elif step_tag == "proof":
            bank.sop_inputs.strongest_proof_titles = [proposed_text]
            upsert_fact_slice(mem, "sop_inputs", bank.sop_inputs)
            await db.commit()
            await callback.message.edit_text(f"✅ {html.escape(proposed_text)}")
            await _advance_to_sop_fit(callback.message, db, mem, lang, edit=False)
        elif step_tag == "fit":
            bank.sop_inputs.selected_courses_labs = [proposed_text]
            upsert_fact_slice(mem, "sop_inputs", bank.sop_inputs)
            await db.commit()
            await callback.message.edit_text(f"✅ {html.escape(proposed_text)}")
            await _advance_to_sop_goal(callback.message, db, mem, lang, edit=False)
        elif step_tag == "goal":
            bank.sop_inputs.post_grad_goal = proposed_text
            upsert_fact_slice(mem, "sop_inputs", bank.sop_inputs)
            await db.commit()
            await callback.message.edit_text(f"✅ {html.escape(proposed_text)}")
            await _finalize_sop(callback.message, mem, db, user_id, lang)


@dp.callback_query(F.data == "sop:skip_question")
async def cb_sop_skip_question(callback: CallbackQuery) -> None:
    user_id = str(callback.from_user.id)
    await callback.answer()
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        await _advance_to_sop_proof(callback.message, db, mem, mem.lang, edit=True)


@dp.callback_query(F.data == "sop:skip_proof")
async def cb_sop_skip_proof(callback: CallbackQuery) -> None:
    user_id = str(callback.from_user.id)
    await callback.answer()
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        await _advance_to_sop_fit(callback.message, db, mem, mem.lang, edit=True)


@dp.callback_query(F.data == "sop:skip_fit")
async def cb_sop_skip_fit(callback: CallbackQuery) -> None:
    user_id = str(callback.from_user.id)
    await callback.answer()
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        await _advance_to_sop_goal(callback.message, db, mem, mem.lang, edit=True)


@dp.callback_query(F.data == "sop:skip_goal")
async def cb_sop_skip_goal(callback: CallbackQuery) -> None:
    user_id = str(callback.from_user.id)
    await callback.answer()
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        await _finalize_sop(callback.message, mem, db, user_id, mem.lang)


@dp.callback_query(F.data.startswith("sop_qual:"))
async def cb_sop_quality_action(callback: CallbackQuery) -> None:
    user_id = str(callback.from_user.id)
    parts = callback.data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        lang = mem.lang
        try:
            selected = [int(i) for i in json.loads(_get_user_rule_kv(mem, "sop_qualities") or "[]")]
        except Exception:
            selected = []

        if action == "toggle" and len(parts) == 3:
            idx = int(parts[2])
            if idx in selected:
                selected.remove(idx)
            else:
                if len(selected) >= 5:
                    await callback.answer(
                        "حداکثر ۵ مورد می‌توانید انتخاب کنید." if lang == "fa" else "You can select up to 5 options.",
                        show_alert=False,
                    )
                    return
                selected.append(idx)
            _set_user_rule_kv(mem, "sop_qualities", json.dumps(selected))
            await db.commit()
            await callback.answer()
            await callback.message.edit_reply_markup(reply_markup=_sop_fit_keyboard(lang, selected))
            return

        if action == "done":
            await callback.answer()
            if selected:
                bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
                chosen_en = [_SOP_QUALITY_PRESETS[i][2] for i in selected if 0 <= i < len(_SOP_QUALITY_PRESETS)]
                chosen_lbl = ", ".join(
                    _SOP_QUALITY_PRESETS[i][0 if lang == "fa" else 1] for i in selected if 0 <= i < len(_SOP_QUALITY_PRESETS)
                )
                bank.sop_inputs.selected_courses_labs = chosen_en
                upsert_fact_slice(mem, "sop_inputs", bank.sop_inputs)
                _set_user_rule_kv(mem, "sop_qualities", "[]")
                await db.commit()
                await callback.message.edit_text(f"✅ {html.escape(chosen_lbl)}")
                await _advance_to_sop_goal(callback.message, db, mem, lang, edit=False)
                return
            await _advance_to_sop_goal(callback.message, db, mem, lang, edit=True)


@dp.callback_query(F.data.startswith("sop_goal:pick:"))
async def cb_sop_goal_pick(callback: CallbackQuery) -> None:
    await callback.answer()
    idx = int(callback.data.split(":", 2)[2])
    if not (0 <= idx < len(_SOP_GOAL_PRESETS)):
        return
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        lang = mem.lang
        fa_lbl, en_lbl, en_val = _SOP_GOAL_PRESETS[idx]
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
        bank.sop_inputs.post_grad_goal = en_val
        upsert_fact_slice(mem, "sop_inputs", bank.sop_inputs)
        await db.commit()
        await callback.message.edit_text(f"✅ {html.escape(fa_lbl if lang == 'fa' else en_lbl)}")
        await _finalize_sop(callback.message, mem, db, user_id, lang)


def _extract_clean_uni(raw_uni: str) -> str:
    """Extract clean university name from combined 'Degree · University' strings."""
    for part in re.split(r"[·|]", raw_uni):
        if any(k in part.lower() for k in ("university", "institute", "college", "دانشگاه")):
            return part.strip()
    return raw_uni.strip()


def duration_format_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("btn_dur_years", lang), callback_data="rec_dur:years")],
            [InlineKeyboardButton(text=t("btn_dur_dates", lang), callback_data="rec_dur:dates")],
        ]
    )


@dp.callback_query(F.data == "flow:rec")
async def cb_start_rec(callback: CallbackQuery) -> None:
    await callback.answer()
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
        lang = mem.lang
        if not _user_has_cv(bank):
            _set_user_rule_kv(mem, "pending_intent", "rec")
            update_working_state(mem, step="ask_has_cv")
            await db.commit()
            msg = (
                "📄 برای نگارش <b>توصیه‌نامه</b> ابتدا به رزومه شما نیاز داریم! لطفاً رزومه را آپلود کنید یا از صفر بسازید:"
                if lang == "fa"
                else "📄 To draft a <b>Recommendation Letter</b>, we need your CV first! Please upload your CV or build one from scratch:"
            )
            await callback.message.answer(msg, reply_markup=has_cv_keyboard(lang))
            return
        raw_uni = bank.education[0].university if bank.education else ""
        home_uni = _extract_clean_uni(raw_uni) if raw_uni else ""
        if home_uni and bank.education:
            bank.education[0].university = home_uni
            upsert_fact_slice(mem, "education", bank.education)
        bank.rec_inputs = RecommendationInputs()
        upsert_fact_slice(mem, "rec_inputs", bank.rec_inputs)
        _set_user_rule_kv(mem, "rec_keep_typed", "")
        update_working_state(mem, step="awaiting_rec_uni")
        await db.commit()
        lang = mem.lang

    if home_uni:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=f"🏛️ {home_uni[:50]}", callback_data="rec:use_cv_uni")]]
        )
        await callback.message.answer(t("ask_rec_uni_cv", lang, uni=html.escape(home_uni)), reply_markup=kb)
    else:
        await callback.message.answer(t("ask_rec_uni", lang))


@dp.callback_query(F.data == "rec:use_cv_uni")
async def cb_rec_use_cv_uni(callback: CallbackQuery) -> None:
    await callback.answer()
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
        home_uni = _extract_clean_uni(bank.education[0].university) if bank.education else "Home University"
        bank.rec_inputs.department = home_uni
        upsert_fact_slice(mem, "rec_inputs", bank.rec_inputs)
        update_working_state(mem, step="awaiting_rec_prof")
        await db.commit()
        lang = mem.lang
    await callback.message.edit_text(t("ask_rec_prof", lang))


@dp.callback_query(F.data.startswith("rec_uni_pick:"))
async def cb_rec_uni_pick(callback: CallbackQuery) -> None:
    await callback.answer()
    idx = int(callback.data.split(":", 1)[1])
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        lang = mem.lang
        candidates = list(mem.pending_fields or [])
        chosen = candidates[idx] if 0 <= idx < len(candidates) else (candidates[0] if candidates else "Home University")
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
        bank.rec_inputs.department = chosen
        upsert_fact_slice(mem, "rec_inputs", bank.rec_inputs)
        update_working_state(mem, step="awaiting_rec_prof", pending_fields=[])
        await db.commit()
    await callback.message.edit_text(t("ask_rec_prof", lang))


@dp.callback_query(F.data.startswith("rec_prof_pick:"))
async def cb_rec_prof_pick(callback: CallbackQuery) -> None:
    await callback.answer()
    idx = int(callback.data.split(":", 1)[1])
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        lang = mem.lang
        candidates = list(mem.pending_fields or [])
        chosen = candidates[idx] if 0 <= idx < len(candidates) else ""
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
        if chosen and chosen != "__keep__":
            _set_user_rule_kv(mem, "rec_keep_typed", "")
            try:
                cand = json.loads(chosen)
                if cand.get("full_name_en"):
                    bank.rec_inputs.professor_name = cand["full_name_en"]
                rank_dept = ", ".join(p for p in [cand.get("academic_rank_en", ""), cand.get("department_en", "")] if p)
                if rank_dept:
                    bank.rec_inputs.professor_title = rank_dept
                if cand.get("email"):
                    bank.rec_inputs.professor_email = cand["email"]
            except Exception:
                bank.rec_inputs.professor_title = chosen
            upsert_fact_slice(mem, "rec_inputs", bank.rec_inputs)
        elif chosen == "__keep__":
            _set_user_rule_kv(mem, "rec_keep_typed", "1")
        update_working_state(mem, step="awaiting_rec_duration_format", pending_fields=[])
        await db.commit()
    await callback.message.edit_text(t("ask_rec_duration_format", lang), reply_markup=duration_format_keyboard(lang))


@dp.callback_query(F.data.startswith("rec_dur:"))
async def cb_rec_dur_format(callback: CallbackQuery) -> None:
    await callback.answer()
    fmt = callback.data.split(":", 1)[1]
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        lang = mem.lang
        update_working_state(mem, step="awaiting_rec_years")
        await db.commit()
    prompt_key = "ask_rec_dates" if fmt == "dates" else "ask_rec_years"
    await callback.message.edit_text(t(prompt_key, lang))


@dp.callback_query(F.data == "rec:skip_courses")
async def cb_rec_skip_courses(callback: CallbackQuery) -> None:
    await callback.answer()
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        update_working_state(mem, step="awaiting_rec_activities")
        await db.commit()
        lang = mem.lang
    await callback.message.edit_text(t("ask_rec_activities", lang), reply_markup=skip_keyboard(lang, "rec:skip_activities"))


@dp.callback_query(F.data == "rec:skip_activities")
async def cb_rec_skip_activities(callback: CallbackQuery) -> None:
    await callback.answer()
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
        bank.rec_inputs.research_or_ta_activities = ""
        upsert_fact_slice(mem, "rec_inputs", bank.rec_inputs)
        update_working_state(mem, step="awaiting_rec_email")
        await db.commit()
        lang = mem.lang
    await callback.message.edit_text(t("ask_rec_email", lang), reply_markup=rec_email_keyboard(lang))


@dp.callback_query(F.data == "rec:find_email")
async def cb_rec_find_email(callback: CallbackQuery) -> None:
    user_id = str(callback.from_user.id)
    await callback.answer()
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        lang = mem.lang
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
        found_email = (bank.rec_inputs.professor_email or "").strip()
        if not found_email:
            await callback.message.edit_text(
                "🔍 Searching for the professor's official university email..."
                if lang == "en"
                else "🔍 در حال جست‌وجوی ایمیل شخصی استاد در دامنه دانشگاه..."
            )
            home_uni = bank.rec_inputs.department or (bank.education[0].university if bank.education else "")
            uni_domain = ""
            if home_uni:
                hdr = await fetch_and_verify_university_header(home_uni, slugify(home_uni), user_id=user_id)
                uni_domain = hdr.official_domain or ""
            found_email = await find_professor_email(
                bank.rec_inputs.professor_name,
                home_uni,
                uni_domain=uni_domain,
                user_id=user_id,
            )
            if found_email:
                bank.rec_inputs.professor_email = found_email
                upsert_fact_slice(mem, "rec_inputs", bank.rec_inputs)
                await db.commit()

        if found_email:
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text=f"✅ {found_email}", callback_data="rec:confirm_email")],
                    [InlineKeyboardButton(text=t("btn_skip", lang), callback_data="rec:skip_email")],
                ]
            )
            msg_txt = (
                f"📧 Found candidate email: <code>{found_email}</code>\nTap to confirm it, type the correct professor email, or tap Skip:"
                if lang == "en"
                else f"📧 این ایمیل پیدا شد: <code>{found_email}</code>\nاگر درست است تایید کنید، یا ایمیل صحیح استاد را بنویسید، یا رد شوید:"
            )
            await callback.message.edit_text(msg_txt, reply_markup=kb)
            return

        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t("btn_skip", lang), callback_data="rec:skip_email")]])
        await callback.message.edit_text(
            "⚠️ Could not verify the professor's personal email online. Please type the professor's email or tap Skip:"
            if lang == "en"
            else "⚠️ ایمیل شخصی استاد پیدا نشد. لطفاً ایمیل صحیح استاد را بنویسید یا رد شوید:",
            reply_markup=kb,
        )


@dp.callback_query(F.data == "rec:confirm_email")
async def cb_rec_confirm_email(callback: CallbackQuery) -> None:
    user_id = str(callback.from_user.id)
    await callback.answer()
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        await _finalize_recommendation(callback.message, mem, db, user_id, mem.lang)


@dp.callback_query(F.data == "rec:skip_email")
async def cb_rec_skip_email(callback: CallbackQuery) -> None:
    user_id = str(callback.from_user.id)
    await callback.answer()
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        lang = mem.lang
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
        bank.rec_inputs.professor_email = ""
        upsert_fact_slice(mem, "rec_inputs", bank.rec_inputs)
        await db.commit()
        await _finalize_recommendation(callback.message, mem, db, user_id, lang)


async def _finalize_recommendation(
    message: Message,
    mem: UserMemory,
    db: AsyncSession,
    user_id: str,
    lang: str,
) -> None:
    bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
    status_msg = await message.answer(
        "📨 Fetching home university letterhead & drafting letter... Please wait until generation finishes and do not send messages."
        if lang == "en"
        else "📨 در حال دریافت سربرگ دانشگاه مبدا و نگارش توصیه‌نامه... لطفاً تا پایان تولید صبر کنید و در این مدت پیامی ارسال نکنید."
    )
    home_uni = bank.rec_inputs.department or (bank.education[0].university if bank.education else "")
    home_logo: str | None = None
    uni_name = home_uni
    uni_location = ""
    uni_domain = ""
    uni_address = ""
    uni_postal_code = ""
    uni_phone = ""
    if home_uni:
        header = await fetch_and_verify_university_header(home_uni, slugify(home_uni), user_id=user_id)
        if header.logo_verified and header.logo_path:
            home_logo = header.logo_path
        uni_name = header.official_name or home_uni
        uni_location = ", ".join(p for p in [header.city, header.country] if p)
        uni_domain = header.official_domain or ""
        uni_address = header.address or ""
        uni_postal_code = header.postal_code or ""
        uni_phone = header.phone or ""
    letterhead = " | ".join(p for p in [uni_name, uni_location, uni_domain] if p) or home_uni

    if not bank.rec_inputs.professor_title and bank.rec_inputs.professor_name and _get_user_rule_kv(mem, "rec_keep_typed") != "1":
        auto_cands = await lookup_professor_candidates(
            bank.rec_inputs.professor_name, uni_name, uni_domain=uni_domain, user_id=user_id
        )
        if auto_cands:
            c0 = auto_cands[0]
            if c0.full_name_en:
                bank.rec_inputs.professor_name = c0.full_name_en
            rank_dept = ", ".join(p for p in [c0.academic_rank_en, c0.department_en] if p)
            if rank_dept:
                bank.rec_inputs.professor_title = rank_dept
            if c0.email and not bank.rec_inputs.professor_email:
                bank.rec_inputs.professor_email = c0.email
            upsert_fact_slice(mem, "rec_inputs", bank.rec_inputs)
            await db.commit()

    rec_ctx = {
        "lang": mem.lang,
        "applicant_name": bank.identity.full_name or "Applicant",
        "home_university": uni_name,
        "degree": bank.education[0].degree if bank.education else "",
        "rec_inputs": bank.rec_inputs.model_dump(),
    }
    ctx = json.dumps(rec_ctx, ensure_ascii=False)
    meta = {
        "letterhead": letterhead,
        "uni_name": uni_name,
        "uni_location": uni_location,
        "uni_domain": uni_domain,
        "uni_address": uni_address,
        "uni_postal_code": uni_postal_code,
        "uni_phone": uni_phone,
        "name": bank.rec_inputs.professor_name or "Faculty Referee",
        "contact": bank.rec_inputs.professor_title or uni_name,
        "prof_email": bank.rec_inputs.professor_email or "",
        "title": f"Letter of Recommendation for {bank.identity.full_name or 'Applicant'}",
    }
    try:
        doc_dict, _, stats = await generate_recommendation_document(ctx, meta, user_id=user_id)
        stem = _person_file_stem(bank.identity.full_name, user_id)
        await save_document_draft(db, user_id, "rec", doc_dict, extra={"stem": stem, "home_logo": home_logo or ""})
        update_working_state(mem, step="ready_to_render", turn_summary="Drafted Recommendation")
        await db.commit()
        draft_dir = _draft_output_dir(user_id)
        out_docx = draft_dir / f"Recommendation_Letter_{stem}.docx"
        out_pdf = draft_dir / f"Recommendation_Letter_{stem}.pdf"
        render_recommendation_docx(doc_dict, out_docx, logo_path=home_logo)
        render_document_pdf(doc_dict, out_pdf, logo_path=home_logo)
        ready_msg = (
            f"✅ Recommendation letter ready ({stats['total_words']} words).\n"
            "Both PDF and editable Word (.docx) files are attached for your professor."
            if lang == "en"
            else f"✅ توصیه‌نامه آماده شد ({stats['total_words']} کلمه).\n"
            "هر دو نسخه PDF و فایل قابل ویرایش Word (.docx) برای بررسی و امضا برای استاد ارسال می‌شوند."
        )
        await status_msg.edit_text(ready_msg)
        await message.answer_document(BufferedInputFile(out_pdf.read_bytes(), filename=out_pdf.name))
        await message.answer_document(
            BufferedInputFile(out_docx.read_bytes(), filename=out_docx.name),
            reply_markup=_doc_edit_keyboard(lang, "rec"),
        )
    except BudgetExceededError as exc:
        await status_msg.edit_text(str(exc))
    except Exception as exc:
        logger.exception("Recommendation generation failed")
        await status_msg.edit_text(f"⚠️ Recommendation draft failed: {exc}")


@dp.callback_query(F.data == "render:cv")
async def cb_render_cv(callback: CallbackQuery) -> None:
    user_id = str(callback.from_user.id)
    if user_id in _RENDERING_USERS:
        await callback.answer("⏳ Still generating your PDF...", show_alert=False)
        return

    _RENDERING_USERS.add(user_id)
    try:
        async with async_session_factory() as db:
            mem = await get_or_create_memory(db, user_id)
            lang = mem.lang

        await callback.answer(t("rendering_wait", lang), show_alert=False)
        wait_msg = await callback.message.answer(t("rendering_wait", lang))
        async with async_session_factory() as db2:
            mem2 = await get_or_create_memory(db2, user_id)
            await _render_and_send_cv(mem2, callback.message, db=db2)
        await wait_msg.delete()
    finally:
        _RENDERING_USERS.discard(user_id)


def _pay_admin_keyboard(order_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ تایید پرداخت", callback_data=f"pay_admin:approve:{order_id}"),
                InlineKeyboardButton(text="❌ رد پرداخت", callback_data=f"pay_admin:reject:{order_id}"),
            ]
        ]
    )


async def _forward_receipt_to_admin(
    bot: Bot | None,
    db: AsyncSession,
    user_id: str,
    username: str,
    receipt_note: str,
    photo_file_id: str = "",
) -> str:
    """Attach receipt info to user's latest pending order and forward to admin Telegram chat."""
    order = (
        await db.execute(
            select(PaymentOrder)
            .where(PaymentOrder.user_id == user_id, PaymentOrder.status == "pending")
            .order_by(PaymentOrder.created_at.desc())
        )
    ).scalar_one_or_none()
    if order is None:
        order = await create_payment_order(db, user_id=user_id)
    order.receipt_note = receipt_note[:1000]
    await db.commit()

    admin_chat = (settings.admin_telegram_chat_id or "").strip()
    if admin_chat and bot is not None:
        caption = (
            f"💳 <b>رسید کارت‌به‌کارت جدید</b>\n"
            f"• سفارش: <code>{order.id}</code>\n"
            f"• کاربر: <code>{user_id}</code> ({html.escape(username or '-')})\n"
            f"• مبلغ دقیق: <b>{order.payable_amount_toman:,} تومان</b>\n"
            f"• توضیح/کد پیگیری: {html.escape(receipt_note or '-')}"
        )
        try:
            if photo_file_id:
                await bot.send_photo(admin_chat, photo=photo_file_id, caption=caption, reply_markup=_pay_admin_keyboard(order.id))
            else:
                await bot.send_message(admin_chat, text=caption, reply_markup=_pay_admin_keyboard(order.id))
        except Exception:
            logger.exception("Failed forwarding payment receipt to admin chat")
    return order.id


def _wallet_text_and_kb(mem: UserMemory, wallet: dict[str, int] | None = None) -> tuple[str, InlineKeyboardMarkup]:
    w = wallet if wallet is not None else get_wallet(mem)
    lang = mem.lang
    is_free = settings.is_free_user(mem.user_id)
    if lang == "fa":
        free_banner = "🆓 <b>حساب تست / رایگان فعال است (دسترسی نامحدود)</b>\n\n" if is_free else ""
        txt = (
            f"{free_banner}💳 <b>کیف پول و اعتبار حساب شما</b>\n"
            f"• رزومه (CV): <b>{w['cv']}</b> | ویرایش رزومه: <b>{w['cv_edits']}</b>\n"
            f"• انگیزه‌نامه (SOP): <b>{w['sop']}</b> | ویرایش SOP: <b>{w['sop_edits']}</b>\n"
            f"• توصیه‌نامه: <b>{w['rec']}</b> | ویرایش توصیه‌نامه: <b>{w['rec_edits']}</b>\n\n"
            f"🎁 <b>تعرفه‌ها و بسته‌های اپلای:</b>\n"
            f"• پکیج کامل (۱ CV + ۱ SOP + ۲ توصیه‌نامه + ۹ ویرایش): <b>۳,۰۰۰,۰۰۰ تومان</b>\n"
            f"• رزومه جدید + ۳ ویرایش: <b>۱,۲۰۰,۰۰۰ تومان</b>\n"
            f"• SOP جدید + ۳ ویرایش: <b>۱,۲۰۰,۰۰۰ تومان</b>\n"
            f"• توصیه‌نامه جدید + ۳ ویرایش: <b>۹۰۰,۰۰۰ تومان</b>\n"
            f"• بسته ۳ ویرایش (CV یا SOP): <b>۴۵۰,۰۰۰</b> | توصیه‌نامه: <b>۳۵۰,۰۰۰</b>\n"
            f"• پکیج ۹ ویرایش کامل (CV + SOP + توصیه‌نامه): <b>۹۹۰,۰۰۰ تومان</b>\n\n"
            f"پشتیبانی: {html.escape(settings.admin_telegram_username)}"
        )
        rows = [
            [InlineKeyboardButton(text="🎁 پکیج کامل اپلای (۳,۰۰۰,۰۰۰ تومان)", callback_data="pay:plan:pro")],
            [
                InlineKeyboardButton(text="📄 رزومه جدید+۳ویرایش (۱,۲۰۰,۰۰۰)", callback_data="pay:plan:new_cv"),
                InlineKeyboardButton(text="✍️ SOP جدید+۳ویرایش (۱,۲۰۰,۰۰۰)", callback_data="pay:plan:new_sop"),
            ],
            [InlineKeyboardButton(text="📨 توصیه‌نامه جدید + ۳ ویرایش (۹۰۰,۰۰۰ تومان)", callback_data="pay:plan:new_rec")],
            [
                InlineKeyboardButton(text="✏️ ۳ ویرایش CV (۴۵۰,۰۰۰)", callback_data="pay:plan:cv_edits"),
                InlineKeyboardButton(text="✏️ ۳ ویرایش SOP (۴۵۰,۰۰۰)", callback_data="pay:plan:sop_edits"),
            ],
            [
                InlineKeyboardButton(text="✏️ ۳ ویرایش توصیه‌نامه (۳۵۰,۰۰۰)", callback_data="pay:plan:rec_edits"),
                InlineKeyboardButton(text="⚡ ۹ ویرایش کامل (۹۹۰,۰۰۰)", callback_data="pay:plan:edits_bundle"),
            ],
        ]
    else:
        txt = (
            f"💳 <b>Your Wallet &amp; Credits</b>\n"
            f"• CV: <b>{w['cv']}</b> | CV Edits: <b>{w['cv_edits']}</b>\n"
            f"• SOP: <b>{w['sop']}</b> | SOP Edits: <b>{w['sop_edits']}</b>\n"
            f"• Recommendation Letters: <b>{w['rec']}</b> | Rec Edits: <b>{w['rec_edits']}</b>\n\n"
            f"🎁 <b>Packages &amp; Add-on Edits (Toman):</b>\n"
            f"• Full Apply Package (1 CV + 1 SOP + 2 Recs + 9 Edits): <b>3,000,000</b>\n"
            f"• New CV + 3 Edits: <b>1,200,000</b> | New SOP + 3 Edits: <b>1,200,000</b>\n"
            f"• New Recommendation + 3 Edits: <b>900,000</b>\n"
            f"• 3 CV Edits / 3 SOP Edits: <b>450,000</b> | 3 Rec Edits: <b>350,000</b>\n"
            f"• 9-Edit Bundle (CV + SOP + Rec): <b>990,000</b>\n\n"
            f"Support: {html.escape(settings.admin_telegram_username)}"
        )
        rows = [
            [InlineKeyboardButton(text="🎁 Full Apply Package (3,000,000 Toman)", callback_data="pay:plan:pro")],
            [
                InlineKeyboardButton(text="📄 New CV+3Edits (1.2M)", callback_data="pay:plan:new_cv"),
                InlineKeyboardButton(text="✍️ New SOP+3Edits (1.2M)", callback_data="pay:plan:new_sop"),
            ],
            [InlineKeyboardButton(text="📨 New Recommendation + 3 Edits (900,000)", callback_data="pay:plan:new_rec")],
            [
                InlineKeyboardButton(text="✏️ 3 CV Edits (450k)", callback_data="pay:plan:cv_edits"),
                InlineKeyboardButton(text="✏️ 3 SOP Edits (450k)", callback_data="pay:plan:sop_edits"),
            ],
            [
                InlineKeyboardButton(text="✏️ 3 Rec Edits (350k)", callback_data="pay:plan:rec_edits"),
                InlineKeyboardButton(text="⚡ 9-Edit Bundle (990k)", callback_data="pay:plan:edits_bundle"),
            ],
        ]
    return txt, InlineKeyboardMarkup(inline_keyboard=rows)


async def _send_pay_invoice(
    db: AsyncSession,
    mem: UserMemory,
    target_msg: Message,
    plan_name: str = "pro",
    edit: bool = False,
) -> None:
    order = await create_payment_order(db, user_id=mem.user_id, plan_name=plan_name)
    update_working_state(mem, step="awaiting_payment_receipt", turn_summary=f"Order={order.id}")
    await db.commit()
    lang = mem.lang
    plan_cfg = PAYMENT_PLANS.get(plan_name) or PAYMENT_PLANS["pro"]
    plan_title = plan_cfg["title_fa" if lang == "fa" else "title_en"]
    card_num = settings.payment_card_number or "6219-8618-4464-5951"
    holder = settings.payment_card_holder or "فایق ظاهری"
    iban = settings.payment_iban or "IR580560611828005500395501"
    admin_user = settings.admin_telegram_username or "@applify_support"
    if lang == "fa":
        txt = (
            f"💳 <b>پرداخت کارت‌به‌کارت (بلوبانک)</b>\n"
            f"• بسته انتخابی: <b>{html.escape(plan_title)}</b>\n"
            f"• کد سفارش: <code>{order.id}</code>\n"
            f"• به نام: <b>{html.escape(holder)}</b>\n"
            f"• شماره کارت: <code>{html.escape(card_num)}</code>\n"
            f"• شماره شبا: <code>{html.escape(iban)}</code>\n"
            f"• مبلغ دقیق جهت تایید خودکار: <b>{order.payable_amount_toman:,} تومان</b>\n\n"
            f"⏱️ لطفاً <b>ظرف ۳۰ دقیقه آینده دقیقاً همین مبلغ</b> را واریز کنید تا پس از پیامک بانک خودکار در کیف پول شما ثبت شود.\n"
            f"⚠️ اگر بیشتر از ۳۰ دقیقه گذشت یا با مبلغ متفاوت واریز کردید، حتماً تصویر رسید را همینجا یا به ادمین {html.escape(admin_user)} بفرستید."
        )
    else:
        txt = (
            f"💳 <b>Card-to-Card Payment (Blu Bank)</b>\n"
            f"• Package: <b>{html.escape(plan_title)}</b>\n"
            f"• Order ID: <code>{order.id}</code>\n"
            f"• Account Holder: <b>{html.escape(holder)}</b>\n"
            f"• Card Number: <code>{html.escape(card_num)}</code>\n"
            f"• Sheba (IBAN): <code>{html.escape(iban)}</code>\n"
            f"• Exact Payable Amount: <b>{order.payable_amount_toman:,} Toman</b>\n\n"
            f"⏱️ Please transfer this <b>exact amount within 30 minutes</b> for instant SMS auto-confirmation.\n"
            f"⚠️ After 30 minutes (or if the amount differs), send your receipt here or message admin {html.escape(admin_user)}."
        )
    if edit:
        await target_msg.edit_text(txt)
    else:
        await target_msg.answer(txt)


@dp.message(Command("wallet"))
async def cmd_wallet(message: Message) -> None:
    user_id = str(message.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        w = await get_wallet_db(db, user_id)
        txt, kb = _wallet_text_and_kb(mem, wallet=w)
    await message.answer(txt, reply_markup=kb)


@dp.callback_query(F.data == "flow:wallet")
async def cb_open_wallet(callback: CallbackQuery) -> None:
    await callback.answer()
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        w = await get_wallet_db(db, user_id)
        txt, kb = _wallet_text_and_kb(mem, wallet=w)
    await callback.message.answer(txt, reply_markup=kb)


@dp.callback_query(F.data.startswith("pay:plan:") | (F.data == "pay:buy_pro"))
async def cb_buy_pro(callback: CallbackQuery) -> None:
    await callback.answer()
    plan_name = callback.data.split(":", 2)[2] if callback.data.startswith("pay:plan:") else "pro"
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        await _send_pay_invoice(db, mem, callback.message, plan_name=plan_name, edit=False)


@dp.message(Command("pay"))
async def cmd_pay(message: Message) -> None:
    user_id = str(message.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        await _send_pay_invoice(db, mem, message, edit=False)


@dp.callback_query(F.data.startswith("edit_doc:"))
async def cb_edit_doc(callback: CallbackQuery) -> None:
    await callback.answer()
    doc_type = callback.data.split(":", 1)[1]
    user_id = str(callback.from_user.id)
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        lang = mem.lang
        draft = await get_latest_document_draft(db, user_id, doc_type)
        if draft is None:
            msg = "⚠️ ابتدا این فایل را بسازید، سپس ویرایش کنید." if lang == "fa" else "⚠️ Please generate the document first before editing."
            await callback.message.answer(msg)
            return
        w = await get_wallet_db(db, user_id)
        if not settings.is_free_user(user_id) and w.get(f"{doc_type}_edits", 0) <= 0:
            no_cred = (
                "💳 اعتبار ویرایش شما برای این سند کافی نیست. لطفاً ابتدا از کیف پول بسته ویرایش تهیه کنید:"
                if lang == "fa"
                else "💳 You have 0 edit credits remaining for this document. Please top up in Wallet:"
            )
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="💳 کیف پول و تعرفه‌ها" if lang == "fa" else "💳 Open Wallet", callback_data="flow:wallet")]]
            )
            await callback.message.answer(no_cred, reply_markup=kb)
            return
        update_working_state(mem, step=f"awaiting_doc_edit:{doc_type}")
        await db.commit()
    prompt = (
        "✏️ دقیقاً چه بخش یا عبارتی را می‌خواهید تغییر دهید؟\n<i>پاسخ خود را تایپ و ارسال کنید (مثال: در پاراگراف دوم تمرکز را بیشتر روی پروژه RAG بگذار یا تاریخ پروژه اول را به 2024 تغییر بده).</i>"
        if lang == "fa"
        else "✏️ What exact change would you like to make?\n<i>Please type and send your edit request (example: emphasize the RAG project more in p2, or update the date to 2024).</i>"
    )
    await callback.message.answer(prompt)


@dp.callback_query(F.data.startswith("pay_admin:"))
async def cb_pay_admin_action(callback: CallbackQuery, bot: Bot) -> None:
    parts = callback.data.split(":", 2)
    if len(parts) != 3:
        await callback.answer()
        return
    action, order_id = parts[1], parts[2]
    async with async_session_factory() as db:
        if action == "approve":
            order = await confirm_payment_order(db, order_id=order_id, source="admin_telegram")
            status_txt = f"✅ سفارش <code>{order_id}</code> توسط ادمین تایید شد."
            user_txt = f"✅ پرداخت شما توسط {settings.admin_telegram_username} تایید شد! (کد سفارش: <code>{order_id}</code>)"
        else:
            order = await reject_payment_order(db, order_id=order_id, source="admin_telegram")
            status_txt = f"❌ سفارش <code>{order_id}</code> رد شد."
            user_txt = f"❌ رسید پرداخت شما (<code>{order_id}</code>) تایید نشد. لطفاً با {settings.admin_telegram_username} تماس بگیرید."

    await callback.answer("Done")
    if callback.message:
        try:
            if callback.message.caption is not None:
                await callback.message.edit_caption(caption=f"{callback.message.caption}\n\n{status_txt}")
            else:
                await callback.message.edit_text(f"{callback.message.text or ''}\n\n{status_txt}")
        except Exception:
            pass
    if order and order.user_id.isdigit():
        try:
            await bot.send_message(int(order.user_id), user_txt)
        except Exception:
            pass


@dp.message(F.photo)
async def handle_payment_receipt_photo(message: Message, bot: Bot) -> None:
    user_id = str(message.from_user.id)
    username = f"@{message.from_user.username}" if message.from_user.username else (message.from_user.full_name or user_id)
    photo_id = message.photo[-1].file_id
    note = (message.caption or "").strip() or "Receipt photo"
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        lang = mem.lang
        order_id = await _forward_receipt_to_admin(bot, db, user_id, username, note, photo_file_id=photo_id)
    msg = (
        f"📩 رسید شما برای سفارش <code>{order_id}</code> ثبت و برای {html.escape(settings.admin_telegram_username)} ارسال شد.\n"
        "به محض دریافت پیامک بانک یا تایید ادمین، به شما اطلاع داده می‌شود."
        if lang == "fa"
        else f"📩 Your receipt for <code>{order_id}</code> was forwarded to {html.escape(settings.admin_telegram_username)}. You will be notified once confirmed."
    )
    await message.answer(msg)


@dp.message(F.document)
async def handle_cv_upload(message: Message, bot: Bot) -> None:
    user_id = str(message.from_user.id)
    tg_file = await bot.get_file(message.document.file_id)
    file_io = await bot.download_file(tg_file.file_path)
    raw = file_io.read()
    bank, gaps = parse_cv_deterministic(raw, message.document.file_name or "cv.pdf")

    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        mem.fact_bank = bank.model_dump()
        update_working_state(mem, step="ready_to_render", pending_fields=gaps)
        await db.commit()
        lang = mem.lang

        contact_str = ", ".join(x for x in [bank.identity.email, bank.identity.phone, bank.identity.github] if x) or "-"
        summary = t(
            "cv_parsed_summary",
            lang,
            name=bank.identity.full_name or "-",
            contact=contact_str,
            projects=len(bank.projects),
            skills=len(bank.skills),
        )
        status_msg = await message.answer(
            summary + "\n\n" + ("🔍 Evaluating your CV against target university metrics..." if lang == "en" else "🔍 در حال ارزیابی رزومه شما بر اساس معیارهای دانشگاه هدف...")
        )
        await _send_score_card(db, mem, status_msg, edit=True)
        pending_intent = _get_user_rule_kv(mem, "pending_intent")
        if pending_intent in ("sop", "rec"):
            _set_user_rule_kv(mem, "pending_intent", "")
            await db.commit()
            if pending_intent == "sop":
                cont_txt = (
                    "✅ رزومه شما ثبت شد! حالا می‌توانید نگارش انگیزه‌نامه (SOP) را ادامه دهید:"
                    if lang == "fa"
                    else "✅ CV saved! Ready to continue drafting your Statement of Purpose (SOP):"
                )
                cont_btn = "✍️ ادامه نگارش SOP" if lang == "fa" else "✍️ Continue to SOP"
            else:
                cont_txt = (
                    "✅ رزومه شما ثبت شد! حالا می‌توانید نگارش توصیه‌نامه را ادامه دهید:"
                    if lang == "fa"
                    else "✅ CV saved! Ready to continue drafting your Recommendation Letter:"
                )
                cont_btn = "📨 ادامه نگارش توصیه‌نامه" if lang == "fa" else "📨 Continue to Recommendation"
            await message.answer(
                cont_txt,
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text=cont_btn, callback_data=f"flow:{pending_intent}")]]
                ),
            )


@dp.message(F.text.in_({"🏠 منوی اصلی", "🏠 Main Menu"}))
async def quick_menu(message: Message) -> None:
    await cmd_start(message)


@dp.message(F.text.in_({"🚀 تنظیم هدف", "🚀 Target Setup"}))
async def quick_setup(message: Message) -> None:
    await cmd_setup(message)


@dp.message(F.text.in_({"📄 رزومه جدید", "📄 New CV"}))
async def quick_new_cv(message: Message) -> None:
    await cmd_new_cv(message)


@dp.message(F.text.in_({"📊 وضعیت من", "📊 My Status"}))
async def quick_status(message: Message) -> None:
    await cmd_status(message)


@dp.message(F.text.in_({"✍️ SOP جدید", "✍️ New SOP"}))
async def quick_new_sop(message: Message) -> None:
    await cmd_new_sop(message)


@dp.message(F.text.in_({"📨 توصیه‌نامه جدید", "📨 New Recommendation"}))
async def quick_new_rec(message: Message) -> None:
    await cmd_new_rec(message)


@dp.message(F.text.in_({"💳 کیف پول", "💳 Wallet"}))
async def quick_wallet(message: Message) -> None:
    await cmd_wallet(message)


@dp.message(F.text)
async def handle_text_step(message: Message, bot: Bot | None = None) -> None:
    user_id = str(message.from_user.id)
    text = (message.text or "").strip()
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, user_id)
        lang = mem.lang
        step = mem.current_step

        val = await validate_step_answer(step, text, lang=lang)
        if not val.is_valid:
            await message.answer(f"⚠️ {val.feedback}")
            return

        if step.startswith("awaiting_doc_edit:"):
            doc_type = step.split(":", 1)[1]
            draft = await get_latest_document_draft(db, user_id, doc_type)
            if draft is None:
                update_working_state(mem, step="ready_to_render")
                await db.commit()
                await message.answer("⚠️ فایل قبلی پیدا نشد." if lang == "fa" else "⚠️ Previous document not found.")
                return
            w = await get_wallet_db(db, user_id)
            if not settings.is_free_user(user_id) and w.get(f"{doc_type}_edits", 0) <= 0:
                update_working_state(mem, step="ready_to_render")
                await db.commit()
                no_cred = (
                    "💳 اعتبار ویرایش شما برای این سند به پایان رسیده است."
                    if lang == "fa"
                    else "💳 You have 0 edit credits left for this document."
                )
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="💳 کیف پول" if lang == "fa" else "💳 Open Wallet", callback_data="flow:wallet")]]
                )
                await message.answer(no_cred, reply_markup=kb)
                return
            wait = await message.answer(
                "✏️ در حال اعمال ویرایش... لطفاً تا پایان تولید صبر کنید و در این مدت پیامی ارسال نکنید."
                if lang == "fa"
                else "✏️ Applying your edit... Please wait until generation finishes and do not send messages."
            )
            extra = dict(draft.extra or {})
            clean_doc = dict(draft.doc_dict or {})
            edited_doc, changed = await apply_user_doc_edit(clean_doc, val.cleaned_value, user_id=user_id, doc_type=doc_type)
            if not changed:
                update_working_state(mem, step="ready_to_render", turn_summary=f"Edit unchanged {doc_type}")
                await db.commit()
                await wait.delete()
                no_chg_msg = (
                    "⚠️ ویرایش اعمال نشد (تغییری در متن ایجاد نشد یا خطای مدل رخ داد). اعتباری از کیف پول شما کسر نشد."
                    if lang == "fa"
                    else "⚠️ Edit could not be applied (no change or model error). No edit credit was deducted."
                )
                await message.answer(no_chg_msg, reply_markup=_doc_edit_keyboard(lang, doc_type))
                return

            stem = extra.get("stem") or _person_file_stem("", user_id)
            draft_dir = _draft_output_dir(user_id)
            try:
                if doc_type == "cv":
                    out_pdf = draft_dir / f"CV_{stem}.pdf"
                    out_docx = draft_dir / f"CV_{stem}.docx"
                    await asyncio.to_thread(
                        render_academic_cv_pdf,
                        edited_doc,
                        out_pdf,
                        page_size_name=extra.get("page_sz", "a4"),
                        target_pages=int(extra.get("tgt_pages", 1)),
                    )
                    await asyncio.to_thread(render_academic_cv_docx, edited_doc, out_docx)
                elif doc_type == "sop":
                    out_pdf = draft_dir / f"SOP_{stem}.pdf"
                    out_docx = draft_dir / f"SOP_{stem}.docx"
                    await asyncio.to_thread(render_document_pdf, edited_doc, out_pdf)
                    await asyncio.to_thread(render_document_docx, edited_doc, out_docx)
                else:
                    out_pdf = draft_dir / f"Recommendation_Letter_{stem}.pdf"
                    out_docx = draft_dir / f"Recommendation_Letter_{stem}.docx"
                    logo = extra.get("home_logo") or None
                    await asyncio.to_thread(render_document_pdf, edited_doc, out_pdf, logo_path=logo)
                    await asyncio.to_thread(render_recommendation_docx, edited_doc, out_docx, logo_path=logo)
            except Exception as exc:
                logger.exception("Render failed after doc edit")
                update_working_state(mem, step="ready_to_render", turn_summary=f"Edit render failed {doc_type}")
                await db.commit()
                await wait.delete()
                await message.answer(f"⚠️ Render failed after edit (no credit deducted): {exc}")
                return

            if not settings.is_free_user(user_id):
                await consume_wallet_credit_db(db, user_id, f"{doc_type}_edits")
            await save_document_draft(db, user_id, doc_type, edited_doc, extra=extra)
            update_working_state(mem, step="ready_to_render", turn_summary=f"Edited {doc_type}")
            await db.commit()
            await wait.delete()
            await message.answer_document(BufferedInputFile(out_pdf.read_bytes(), filename=out_pdf.name))
            await message.answer_document(
                BufferedInputFile(out_docx.read_bytes(), filename=out_docx.name),
                reply_markup=_doc_edit_keyboard(lang, doc_type),
            )
            return

        if step == "awaiting_payment_receipt":
            username = f"@{message.from_user.username}" if getattr(message.from_user, "username", None) else user_id
            order_id = await _forward_receipt_to_admin(bot, db, user_id, username, val.cleaned_value)
            msg = (
                f"📩 کد پیگیری/رسید شما برای سفارش <code>{order_id}</code> ثبت و برای {html.escape(settings.admin_telegram_username)} ارسال شد."
                if lang == "fa"
                else f"📩 Your receipt note for <code>{order_id}</code> was forwarded to {html.escape(settings.admin_telegram_username)}."
            )
            await message.answer(msg)
            return

        if step == "awaiting_country":
            country_en = _normalize_country(val.cleaned_value)
            mem.target_country = country_en
            update_working_state(mem, step="awaiting_university", turn_summary=f"Country={country_en}")
            await db.commit()
            await message.answer(t("ask_university", lang, country=val.cleaned_value))
            return

        if step == "awaiting_university":
            mem.target_university = val.cleaned_value
            update_working_state(mem, step="awaiting_degrees", turn_summary=f"Uni={val.cleaned_value}")
            await db.commit()
            await message.answer(t("ask_degrees", lang))
            return

        if step == "awaiting_degrees":
            status_msg = await message.answer(t("searching_programs", lang, university=mem.target_university, pref=val.cleaned_value))
            deg_lvl = next((r.split("=", 1)[1] for r in (mem.user_rules or []) if r.startswith("target_level=")), "MSc")
            programs = await discover_relevant_programmes(
                university=mem.target_university,
                country=mem.target_country or "EU",
                user_preference=val.cleaned_value,
                user_id=user_id,
                degree_level=deg_lvl,
                max_programs=10,
            )
            if not programs:
                programs = ["MSc Computer Science", "MSc Artificial Intelligence", "MSc Data Science"]

            mem.target_degrees = programs
            update_working_state(mem, step="awaiting_program_choice", turn_summary=f"Found {len(programs)} programs")
            await db.commit()

            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text=f"🎓 {prog}", callback_data=f"prog:{i}")] for i, prog in enumerate(programs)]
            )
            await status_msg.edit_text(t("pick_program", lang, university=mem.target_university), reply_markup=kb)
            return

        if step == "awaiting_research_focus":
            focus = "" if val.is_negative_skip else val.cleaned_value
            await _run_programme_research_and_continue(db, mem, message, focus_topic=focus, edit=False)
            return

        if step == "awaiting_scratch_identity":
            bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
            _parse_scratch_identity(val.cleaned_value, bank)
            mem.fact_bank = bank.model_dump()
            update_working_state(mem, step="awaiting_scratch_education", turn_summary="ScratchIdentity=OK")
            await db.commit()
            await message.answer(t("ask_scratch_education", lang))
            return

        if step == "awaiting_scratch_education":
            bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
            _parse_scratch_education(val.cleaned_value, bank)
            mem.fact_bank = bank.model_dump()
            update_working_state(mem, step="awaiting_scratch_skills", turn_summary="ScratchEdu=OK")
            await db.commit()
            await message.answer(t("ask_scratch_skills", lang))
            return

        if step == "awaiting_scratch_skills":
            bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
            _parse_scratch_skills(val.cleaned_value, bank)
            mem.fact_bank = bank.model_dump()
            update_working_state(mem, step="awaiting_scratch_projects", turn_summary="ScratchSkills=OK")
            await db.commit()
            await message.answer(t("ask_scratch_projects", lang), reply_markup=skip_keyboard(lang, "scratch:skip_projects"))
            return

        if step == "awaiting_scratch_projects":
            bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
            if not val.is_negative_skip:
                _parse_scratch_projects(val.cleaned_value, bank)
                mem.fact_bank = bank.model_dump()
            update_working_state(mem, step="awaiting_ta", turn_summary=f"ScratchProjects={len(bank.projects)}")
            await db.commit()
            await message.answer(t("ask_ta", lang), reply_markup=yes_no_keyboard(lang, "ta"))
            return

        if step == "awaiting_ta_details":
            bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
            if val.is_negative_skip:
                bank.ta_experience.has_ta = False
                bank.ta_experience.entries = []
            else:
                wait = await message.answer("⏳ لطفاً کمی صبر کنید..." if lang == "fa" else "⏳ Please wait...")
                bank.ta_experience.has_ta = True
                tr = await translate_ta_to_english(val.cleaned_value, user_id)
                bank.ta_experience.entries.append(tr.model_dump())
                await wait.delete()
            upsert_fact_slice(mem, "ta_experience", bank.ta_experience)
            update_working_state(mem, step="awaiting_volunteer", turn_summary=f"TA={bank.ta_experience.has_ta}")
            await db.commit()
            await message.answer(t("ask_volunteer", lang), reply_markup=yes_no_keyboard(lang, "vol"))
            return

        if step == "awaiting_vol_details":
            bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
            if val.is_negative_skip:
                bank.volunteer_work.has_volunteer = False
                bank.volunteer_work.entries = []
            else:
                wait = await message.answer("⏳ لطفاً کمی صبر کنید..." if lang == "fa" else "⏳ Please wait...")
                bank.volunteer_work.has_volunteer = True
                tr_v = await translate_volunteer_to_english(val.cleaned_value, user_id)
                bank.volunteer_work.entries.append(tr_v.model_dump())
                await wait.delete()
            upsert_fact_slice(mem, "volunteer_work", bank.volunteer_work)
            if not (bank.education and bank.education[0].gpa) or not bank.identity.github or not bank.identity.phone:
                update_working_state(mem, step="awaiting_gpa_links", turn_summary=f"Vol={bank.volunteer_work.has_volunteer}")
                await db.commit()
                await message.answer(t("ask_gpa_links", lang), reply_markup=skip_keyboard(lang, "skip:gaps"))
            else:
                wait = await message.answer("⏳ لطفاً کمی صبر کنید..." if lang == "fa" else "⏳ Please wait...")
                await _send_score_card(db, mem, wait, edit=True)
            return

        if step == "awaiting_gpa_links":
            bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
            if not val.is_negative_skip:
                norm = val.cleaned_value.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
                gpa_m = re.search(r"(\d{1,2}(?:\.\d{1,2})?)\s*(?:/|از|out of)\s*(\d{1,2}(?:\.\d+)?)", norm, re.IGNORECASE)
                if gpa_m:
                    if not bank.education:
                        bank.education.append(EducationEntry())
                    bank.education[0].gpa = gpa_m.group(1)
                    bank.education[0].scale = gpa_m.group(2)
                    upsert_fact_slice(mem, "education", bank.education)
                phone_m = re.search(r"\+?\d[\d\s\-()]{7,16}\d", norm)
                if phone_m:
                    bank.identity.phone = phone_m.group(0).strip()
                if "تهران" in val.cleaned_value:
                    bank.identity.city_country = "Tehran, Iran"
                for u in re.findall(r"(?:https?://)?(?:github\.com|linkedin\.com|scholar\.google\.com)/\S+", norm, re.IGNORECASE):
                    full_u = u if u.startswith("http") else f"https://{u}"
                    if "github.com" in full_u.lower():
                        bank.identity.github = full_u
                    elif "linkedin.com" in full_u.lower():
                        bank.identity.linkedin = full_u
                    elif "scholar.google" in full_u.lower():
                        bank.identity.scholar = full_u
                upsert_fact_slice(mem, "identity", bank.identity)
            await _send_score_card(db, mem, message, edit=False)
            return

        if step in {"awaiting_cv_improvements", "awaiting_cv_extra"}:
            bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
            qs = list(mem.pending_fields or [])
            current_q = _humanize_gap_question(qs[0], lang) if qs else "Additional info"

            if not val.is_negative_skip:
                bank.improvement_qa.append({"q": current_q, "a": val.cleaned_value})
                bank.raw_cv_text = f"{bank.raw_cv_text}\n[Q]: {current_q}\n[A]: {val.cleaned_value}".strip()
                mem.fact_bank = bank.model_dump()

            if step == "awaiting_cv_extra":
                wait = await message.answer(
                    "⏳ در حال بهینه‌سازی رزومه و محاسبه امتیاز جدید، لطفاً تا پایان تولید صبر کنید و در این مدت پیامی ارسال نکنید..."
                    if lang == "fa"
                    else "⏳ Optimizing CV & recalculating score, please wait until it finishes and do not send messages..."
                )
                qa_notes = "\n\n".join(
                    f"[Q]: {item.get('q', '')}\n[A]: {item.get('a', '')}" for item in bank.improvement_qa if item.get("a")
                )
                all_notes = qa_notes or "\n".join(
                    line for line in bank.raw_cv_text.splitlines() if line.startswith("[Q]:") or line.startswith("[A")
                )
                uni_reqs = await _get_uni_cv_requirements(db, mem)
                bank, changes_made = await apply_cv_improvements(
                    bank,
                    all_notes or val.cleaned_value,
                    user_id,
                    target_uni=mem.target_university,
                    target_degrees=mem.target_degrees,
                    lang=lang,
                    uni_requirements=uni_reqs,
                )
                mem.fact_bank = bank.model_dump()
                await db.commit()
                await _send_score_card(db, mem, wait, edit=True, is_improved=True, changes_made=changes_made)
                return

            if qs:
                qs.pop(0)
                mem.pending_fields = qs
            await db.commit()
            await _ask_next_improve_question(db, mem, message, edit=False)
            return

        if step in {"awaiting_sop_question", "awaiting_sop_input"}:
            bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
            if not val.is_negative_skip:
                bank.sop_inputs.core_question = val.cleaned_value
                upsert_fact_slice(mem, "sop_inputs", bank.sop_inputs)
            await _advance_to_sop_proof(message, db, mem, lang, edit=False)
            return

        if step == "awaiting_sop_proof":
            bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
            if not val.is_negative_skip:
                bank.sop_inputs.strongest_proof_titles = [val.cleaned_value]
                upsert_fact_slice(mem, "sop_inputs", bank.sop_inputs)
            await _advance_to_sop_fit(message, db, mem, lang, edit=False)
            return

        if step == "awaiting_sop_uni_fit":
            bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
            if not val.is_negative_skip:
                bank.sop_inputs.selected_courses_labs = [val.cleaned_value]
                upsert_fact_slice(mem, "sop_inputs", bank.sop_inputs)
            await _advance_to_sop_goal(message, db, mem, lang, edit=False)
            return

        if step == "awaiting_sop_goal":
            bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
            if not val.is_negative_skip:
                bank.sop_inputs.post_grad_goal = val.cleaned_value
                upsert_fact_slice(mem, "sop_inputs", bank.sop_inputs)
                await db.commit()
            await _finalize_sop(message, mem, db, user_id, lang)
            return

        if step == "awaiting_rec_uni":
            status_msg = await message.answer("🔍 Searching university..." if lang == "en" else "🔍 در حال جست‌وجوی دانشگاه...")
            import httpx

            matches: list[str] = []
            try:
                async with httpx.AsyncClient(timeout=8.0) as client:
                    r = await client.get("https://api.openalex.org/institutions", params={"search": val.cleaned_value, "per-page": 3})
                    if r.status_code == 200:
                        matches = [inst.get("display_name", "") for inst in r.json().get("results", []) if inst.get("display_name")][:3]
            except Exception:
                pass

            if len(matches) >= 2:
                mem.pending_fields = matches
                update_working_state(mem, step="awaiting_rec_uni_pick")
                await db.commit()
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text=f"🏛️ {m[:50]}", callback_data=f"rec_uni_pick:{i}")] for i, m in enumerate(matches)]
                )
                await status_msg.edit_text("Select the matching university:" if lang == "en" else "دانشگاه دقیق را انتخاب کنید:", reply_markup=kb)
                return

            bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
            bank.rec_inputs.department = matches[0] if matches else val.cleaned_value
            upsert_fact_slice(mem, "rec_inputs", bank.rec_inputs)
            update_working_state(mem, step="awaiting_rec_prof")
            await db.commit()
            await status_msg.edit_text(t("ask_rec_prof", lang))
            return

        if step == "awaiting_rec_prof":
            bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
            bank.rec_inputs.professor_name = val.cleaned_value
            bank.rec_inputs.professor_title = ""
            bank.rec_inputs.professor_email = ""
            upsert_fact_slice(mem, "rec_inputs", bank.rec_inputs)
            await db.commit()

            status_msg = await message.answer("🔍 Searching for professor..." if lang == "en" else "🔍 در حال جست‌وجوی مشخصات و مرتبه علمی استاد...")
            uni_q = bank.rec_inputs.department or ""
            uni_dom = ""
            if uni_q:
                hdr = await fetch_and_verify_university_header(uni_q, slugify(uni_q), user_id=user_id)
                uni_dom = hdr.official_domain or ""
            cands = await lookup_professor_candidates(val.cleaned_value, uni_q, uni_domain=uni_dom, user_id=user_id)
            if cands:
                mem.pending_fields = [c.model_dump_json() for c in cands]
                update_working_state(mem, step="awaiting_rec_prof_pick")
                await db.commit()
                rows = []
                for i, c in enumerate(cands):
                    desc = " — ".join(p for p in [c.full_name_en, c.academic_rank_en or c.department_en] if p)
                    rows.append([InlineKeyboardButton(text=f"✅ {desc[:54]}", callback_data=f"rec_prof_pick:{i}")])
                keep_lbl = f"✏️ فقط نام تایپ‌شده: {val.cleaned_value[:28]}" if lang == "fa" else f"✏️ Keep typed name only: {val.cleaned_value[:25]}"
                rows.append([InlineKeyboardButton(text=keep_lbl, callback_data="rec_prof_pick:99")])
                await status_msg.edit_text(
                    "Confirm the matching professor profile:" if lang == "en" else "پروفایل دقیق و مرتبه علمی استاد را تایید کنید:",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                )
                return

            update_working_state(mem, step="awaiting_rec_duration_format")
            await db.commit()
            await status_msg.edit_text(t("ask_rec_duration_format", lang), reply_markup=duration_format_keyboard(lang))
            return

        if step == "awaiting_rec_years":
            bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
            bank.rec_inputs.years_known = val.cleaned_value
            upsert_fact_slice(mem, "rec_inputs", bank.rec_inputs)
            update_working_state(mem, step="awaiting_rec_courses")
            await db.commit()
            await message.answer(t("ask_rec_courses", lang), reply_markup=skip_keyboard(lang, "rec:skip_courses"))
            return

        if step == "awaiting_rec_courses":
            bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
            if not val.is_negative_skip:
                bank.rec_inputs.courses_taught = [val.cleaned_value]
            upsert_fact_slice(mem, "rec_inputs", bank.rec_inputs)
            update_working_state(mem, step="awaiting_rec_activities")
            await db.commit()
            await message.answer(t("ask_rec_activities", lang), reply_markup=skip_keyboard(lang, "rec:skip_activities"))
            return

        if step == "awaiting_rec_activities":
            bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
            bank.rec_inputs.research_or_ta_activities = "" if val.is_negative_skip else val.cleaned_value
            upsert_fact_slice(mem, "rec_inputs", bank.rec_inputs)
            update_working_state(mem, step="awaiting_rec_email")
            await db.commit()
            await message.answer(t("ask_rec_email", lang), reply_markup=rec_email_keyboard(lang))
            return

        if step == "awaiting_rec_email":
            bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
            bank.rec_inputs.professor_email = "" if val.is_negative_skip else val.cleaned_value
            upsert_fact_slice(mem, "rec_inputs", bank.rec_inputs)
            await db.commit()
            await _finalize_recommendation(message, mem, db, user_id, lang)
            return

    await message.answer(_menu_text("fa", False), reply_markup=main_menu_keyboard("fa"))


@dp.errors()
async def on_bot_error(event: ErrorEvent) -> None:
    logger.exception("Unhandled Telegram dispatcher error: %s", event.exception)
    msg = event.update.message or (event.update.callback_query.message if event.update.callback_query else None)
    if msg:
        try:
            await msg.answer("⚠️ خطایی هنگام پردازش این مرحله رخ داد. لطفاً دوباره تلاش کنید یا /start را بزنید.")
        except Exception:
            pass


async def main() -> None:
    if not settings.telegram_bot_token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured.")
    await init_db()
    bot = Bot(token=settings.telegram_bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    await bot.set_my_commands(
        [
            BotCommand(command="start", description="منوی اصلی و شروع کار با ربات"),
            BotCommand(command="menu", description="نمایش منوی اصلی و دکمه‌های سریع"),
            BotCommand(command="setup", description="تنظیم مقطع، کشور، دانشگاه و رشته هدف"),
            BotCommand(command="new_cv", description="ساخت یا آپلود رزومه جدید (CV)"),
            BotCommand(command="score", description="ارزیابی و مشاهده امتیاز رزومه (از ۱۰۰)"),
            BotCommand(command="improve", description="بهینه‌سازی مرحله‌ای رزومه"),
            BotCommand(command="new_sop", description="نگارش انگیزه‌نامه حرفه‌ای (SOP)"),
            BotCommand(command="new_rec", description="نگارش توصیه‌نامه استاد (فایل Word)"),
            BotCommand(command="wallet", description="کیف پول و خرید پکیج اپلای"),
            BotCommand(command="pay", description="پرداخت کارت‌به‌کارت بلوبانک"),
            BotCommand(command="status", description="مشاهده وضعیت پروفایل و مدارک من"),
            BotCommand(command="lang", description="تغییر زبان ربات (فارسی / English)"),
        ]
    )
    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())

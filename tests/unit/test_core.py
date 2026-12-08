import asyncio
import io
import json
from pathlib import Path

import docx
import pytest
from PIL import Image
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from app.core.cost_control import BudgetExceededError, CostTracker
from app.core.observability import init_phoenix_tracing
from app.db.models import UserMemory
from app.schemas.facts import EducationEntry, TAExperience, VerifiedFactBank
from app.services.cv.parser import parse_cv_deterministic
from app.services.drafting.doc_engine import InProcessDocEditor
from app.services.evaluator.scorer import check_cross_doc_coverage, score_alignment_deterministic
from app.services.memory.store import add_user_rule, build_prompt_context, update_working_state
from app.services.queue.worker import LocalAsyncQueue
from app.services.search.logo_verifier import verify_image_bytes
from app.services.search.router import MultiSearchRouter, SearchHit


def _make_pdf_cv() -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    c.drawString(50, 780, "Arvin Zaheri")
    c.drawString(50, 760, "arvin@example.com | https://github.com/arvin")
    c.drawString(50, 740, "Urmia University - BSc Computer Engineering - GPA: 18.97/20")
    c.drawString(50, 720, "Teaching Assistant for Data Structures")
    c.drawString(50, 700, "Skills: Python, PyTorch, FastAPI")
    c.showPage()
    c.save()
    return buf.getvalue()


def _make_docx_cv() -> bytes:
    d = docx.Document()
    d.add_paragraph("Sara Ahmadi")
    d.add_paragraph("sara@example.com")
    d.add_paragraph("University of Tehran - GPA: 17.5/20")
    d.add_paragraph("Volunteer mentoring for ACM chapter")
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def test_deterministic_cv_parser_pdf_and_docx() -> None:
    bank_pdf, gaps_pdf = parse_cv_deterministic(_make_pdf_cv(), "cv.pdf")
    assert bank_pdf.identity.email == "arvin@example.com"
    assert bank_pdf.education[0].gpa == "18.97"
    assert bank_pdf.ta_experience.has_ta is True
    assert "ask_volunteer" in gaps_pdf

    bank_docx, gaps_docx = parse_cv_deterministic(_make_docx_cv(), "cv.docx")
    assert bank_docx.identity.email == "sara@example.com"
    assert bank_docx.volunteer_work.has_volunteer is True
    assert "ask_ta" in gaps_docx


@pytest.mark.asyncio
async def test_search_router_failover() -> None:
    class FailingBackend:
        name = "fail"

        async def search(self, query: str, max_results: int = 5) -> list[SearchHit]:
            raise RuntimeError("rate limited")

    class WorkingBackend:
        name = "backup"

        async def search(self, query: str, max_results: int = 5) -> list[SearchHit]:
            return [SearchHit(title="TU Delft MSc CS", url="https://tudelft.nl/cs", snippet="Courses", source="backup")]

    router = MultiSearchRouter(backends=[FailingBackend(), WorkingBackend()])
    hits = await router.search("TU Delft CS")
    assert len(hits) == 1
    assert hits[0].source == "backup"


def test_zero_llm_logo_verifier() -> None:
    good = io.BytesIO()
    Image.new("RGBA", (128, 128), color=(0, 50, 120, 255)).save(good, format="PNG")
    assert verify_image_bytes(good.getvalue()) is True

    tiny = io.BytesIO()
    Image.new("RGBA", (1, 1)).save(tiny, format="PNG")
    assert verify_image_bytes(tiny.getvalue()) is False
    assert verify_image_bytes(b"not-an-image") is False


def test_two_tier_memory_and_i18n_parity() -> None:
    mem = UserMemory(user_id="u1", lang="fa", fact_bank=VerifiedFactBank().model_dump())
    for i in range(5):
        update_working_state(mem, step=f"s{i}", turn_summary=f"turn {i}")
    assert len(mem.turn_summaries) == 3

    for i in range(12):
        add_user_rule(mem, f"rule number {i}")
    assert len(mem.user_rules) == 10

    ctx = build_prompt_context(mem, ["education"])
    assert "education" in ctx
    assert "rec_inputs" not in ctx

    i18n_dir = Path(__file__).resolve().parents[2] / "app" / "i18n"
    en = json.loads((i18n_dir / "en.json").read_text(encoding="utf-8"))
    fa = json.loads((i18n_dir / "fa.json").read_text(encoding="utf-8"))
    assert set(en.keys()) == set(fa.keys())


def test_doc_editor_humanizer_and_sepia_stats() -> None:
    ed = InProcessDocEditor()
    idx = ed.add_sentence("p1", "I leveraged a robust pipeline to foster innovation.")
    with pytest.raises(ValueError):
        ed.edit_sentence("p1", idx, "I leveraged a robust pipeline to foster innovation.")  # 0 words changed

    ed.edit_sentence("p1", idx, "I leveraged a solid pipeline to foster innovation.")  # 1-word edit allowed
    ed.edit_sentence("p1", idx, "I built a retrieval pipeline and tested error rates on 400 queries.")
    st = ed.stats()
    assert st.add_count == 1
    assert st.edit_count == 2
    assert st.is_clean is True

    # Verify banned word + contrast detection
    ed2 = InProcessDocEditor()
    i2 = ed2.add_sentence("p1", "It is not just fast, but also robust.")
    ed2.edit_sentence("p1", i2, "It is not just fast, but also a robust system.")
    assert any("banned" in f or "contrast" in f for f in ed2.stats().flags)


def test_alignment_and_cross_doc_coverage() -> None:
    bank = VerifiedFactBank(
        education=[EducationEntry(gpa="18.97", scale="20")],
        ta_experience=TAExperience(has_ta=True),
    )
    score = score_alignment_deterministic(bank, None, sop_text="My research focuses on retrieval.")
    assert 0 <= score.total_score <= 100

    bad_cross = check_cross_doc_coverage(
        bank,
        sop_text="I had transferred credits from my prior university. " + "word " * 130,
        rec_text="Great student. " * 30,
    )
    assert bad_cross.is_consistent is False
    assert len(bad_cross.warnings) >= 2


@pytest.mark.asyncio
async def test_bounded_async_queue() -> None:
    from app.db.session import init_db

    await init_db()
    q = LocalAsyncQueue()

    async def _job():
        await asyncio.sleep(0.01)
        return {"ok": True}

    job_id = await q.enqueue("u1", "pdf", _job)
    await asyncio.sleep(0.05)
    assert job_id


def test_cost_control_and_phoenix_disabled_by_default() -> None:
    tracker = CostTracker()
    tracker.check_budget("u_cost")
    cost = tracker.record_usage("u_cost", "openai:gpt-6.1-luna", input_tokens=1000, output_tokens=500)
    assert cost > 0
    assert tracker.get_user_spend("u_cost") == round(cost, 6)

    tracker._user_spend["u_cost"] = 10.0
    with pytest.raises(BudgetExceededError):
        tracker.check_budget("u_cost")

    assert init_phoenix_tracing() is False


@pytest.mark.asyncio
async def test_answer_validator_negative_skip() -> None:
    from app.services.drafting.validator import validate_step_answer

    res_en = await validate_step_answer("awaiting_ta_details", "no", lang="en")
    assert res_en.is_valid is True and res_en.is_negative_skip is True

    res_fa = await validate_step_answer("awaiting_ta_details", "ندارم", lang="fa")
    assert res_fa.is_valid is True and res_fa.is_negative_skip is True


def test_render_recommendation_docx(tmp_path) -> None:
    from docx import Document
    from app.services.rendering.docx_renderer import render_recommendation_docx

    doc_dict = {
        "metadata": {
            "uni_name": "University of Kurdistan",
            "uni_location": "Sanandaj, Iran",
            "uni_address": "Pasdaran Blvd, Sanandaj, Iran",
            "uni_postal_code": "6617715175",
            "uni_phone": "+98 87 33664600",
            "uni_domain": "uok.ac.ir",
            "name": "Dr. Amanj Khoramian",
            "contact": "Assistant Professor, Faculty of Engineering, University of Kurdistan",
            "prof_email": "a.khoramian@uok.ac.ir",
            "title": "Letter of Recommendation for Arvin Zaheri",
        },
        "section_order": ["salutation", "p1", "p2", "closing"],
        "sections": {
            "salutation": "To Whom It May Concern,",
            "p1": "I am pleased to recommend Arvin Zaheri for graduate study.",
            "p2": "He served as Teaching Assistant for Software Engineering with strong dedication.",
            "closing": "Sincerely,",
        },
    }
    out_docx = tmp_path / "rec.docx"
    render_recommendation_docx(doc_dict, out_docx)
    assert out_docx.exists() and out_docx.stat().st_size > 1000

    parsed = Document(str(out_docx))
    all_text = "\n".join(p.text for p in parsed.paragraphs)
    for table in parsed.tables:
        for row in table.rows:
            for cell in row.cells:
                all_text += "\n" + cell.text
    assert "University of Kurdistan" in all_text
    assert "Pasdaran Blvd, Sanandaj, Iran" in all_text
    assert "6617715175" in all_text
    assert "+98 87 33664600" in all_text
    assert "To Whom It May Concern," in all_text
    assert "a.khoramian@uok.ac.ir" in all_text
    assert "Dr. Amanj Khoramian" in all_text
    # Ensure footer left cell does not duplicate "University of Kurdistan"
    footer_left_text = parsed.tables[-1].rows[0].cells[0].text
    assert footer_left_text.count("University of Kurdistan") == 1


def test_logo_filename_filter() -> None:
    from app.services.search.logo_verifier import _is_logo_filename

    assert _is_logo_filename("File:UOK-logo.png") is True
    assert _is_logo_filename("https://uok.ac.ir/documents/48716/48751/logo+%281%29.png/abc") is True
    assert _is_logo_filename("University of Kurdistan.jpg") is False
    assert _is_logo_filename("File:Commons-logo.svg") is False
    assert _is_logo_filename("File:Campus_header_banner.jpg") is False


@pytest.mark.asyncio
async def test_research_university_profile_fetches_requirements(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings
    from app.db.session import async_session_factory, init_db
    from app.services.search.router import SearchHit
    from app.services.search.university_research import research_university_profile

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "openai_api_key", "")
    monkeypatch.setattr(settings, "gemini_api_key", "")
    await init_db()

    class _FakeRouter:
        async def search(self, query: str, max_results: int = 6):
            if "statement of purpose" in query:
                return [
                    SearchHit(
                        title="CV and Motivation Letter Guidelines",
                        url="https://tu-berlin.de/cv",
                        snippet="Submit a tabular CV (max 2 pages) listing coursework and ECTS.",
                        source="fake",
                    ),
                    SearchHit(
                        title="Statement of Purpose Requirements",
                        url="https://tu-berlin.de/sop",
                        snippet="Motivation letter must explain thesis work and fit to TU Berlin labs.",
                        source="fake",
                    ),
                ]
            if "admission requirements" in query:
                return [
                    SearchHit(
                        title="MSc Computer Science Admission",
                        url="https://tu-berlin.de/adm",
                        snippet="Requires 36 ECTS in Theoretical CS and TOEFL >= 95.",
                        source="fake",
                    )
                ]
            return [SearchHit(title="Machine Learning Track", url="https://tu-berlin.de/ml", snippet="ML courses", source="fake")]

    class _FakeOpenAlex:
        async def search_authors_and_works(self, university: str, topic: str, max_results: int = 6):
            return {"professors": [{"name": "Prof. Klaus-Robert Müller", "topic": "Machine Learning"}], "works": []}

    async with async_session_factory() as db:
        uk = await research_university_profile(
            db,
            "Germany",
            "TU Berlin",
            ["MSc Computer Science"],
            router=_FakeRouter(),
            openalex=_FakeOpenAlex(),
        )
        assert uk.header_details["cv_requirements"]
        assert "tabular CV" in uk.header_details["cv_requirements"][0]
        assert uk.header_details["sop_requirements"]
        assert "Motivation letter" in " ".join(uk.header_details["sop_requirements"])
        assert uk.header_details["admission_requirements"]
        assert "36 ECTS" in uk.header_details["admission_requirements"][0]
        assert any("tabular CV" in p or "Motivation letter" in p for p in uk.priorities)


def test_cv_parser_skips_academic_cv_header() -> None:
    from app.bot.bot import _person_file_stem, _safe_applicant_name
    from app.services.cv.parser import parse_cv_deterministic

    raw = b"Academic CV\nCurriculum Vitae\nArvin Zaheri\narvin@example.com\nUniversity of Kurdistan\n"
    bank, _ = parse_cv_deterministic(raw, "cv.txt")
    assert bank.identity.full_name == "Arvin Zaheri"
    assert _safe_applicant_name("Academic CV") == ""
    assert _person_file_stem("Academic CV", "12345") == "12345"
    assert _person_file_stem("Arvin Zaheri", "12345") == "Arvin_Zaheri"


@pytest.mark.asyncio
async def test_blu_bank_sms_parser_and_payment_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime, timedelta, timezone
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy import select
    from app.core.config import settings
    from app.db.models import PaymentOrder
    from app.db.session import async_session_factory, init_db
    from app.main import app
    from app.services.memory.store import get_or_create_memory
    from app.services.payments.card_to_card import get_wallet, parse_blu_bank_sms

    # Parser unit checks (Persian numerals, dots like 3.000.000, commas, Rial with extra 0)
    p_rial = parse_blu_bank_sms("بلوبانک\nواریز به حساب: ۳۰.۰۰۴.۱۲۰ ریال\nکد پیگیری: 981234")
    assert p_rial is not None and p_rial.amount_toman == 3000412 and p_rial.tracking_code == "981234"

    p_dot_toman = parse_blu_bank_sms("واریز مبلغ 3.000.515 تومان به حساب شما انجام شد")
    assert p_dot_toman is not None and p_dot_toman.amount_toman == 3000515

    p_dot_rial_nounit = parse_blu_bank_sms("بلوبانک\nواریز +30.006.100")
    assert p_dot_rial_nounit is not None and p_dot_rial_nounit.amount_toman == 3000610

    assert parse_blu_bank_sms("برداشت از حساب: ۳۰.۰۰۴.۱۲۰ ریال") is None

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "payment_sms_webhook_secret", "sms-secret")
    monkeypatch.setattr(settings, "payment_admin_api_secret", "admin-secret")
    monkeypatch.setattr(settings, "telegram_bot_token", "")
    await init_db()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Default 3M Toman order -> generates unique amount > 3,000,000 & SMS webhook auto-confirms Rial (extra 0)
        o1 = (await client.post("/api/v1/payments/orders", json={"user_id": "u_sms"})).json()
        assert o1["base_amount_toman"] == 3_000_000
        assert o1["payable_amount_toman"] > 3_000_000
        amt1_rial_dotted = f"{o1['payable_amount_toman'] * 10:,}".replace(",", ".")

        unauth = await client.post("/api/v1/payments/sms-webhook", json={"text": f"واریز {amt1_rial_dotted} ریال"})
        assert unauth.status_code == 401

        wh = await client.post(
            "/api/v1/payments/sms-webhook",
            headers={"X-SMS-Token": "sms-secret"},
            json={"sender": "BlueBank", "text": f"واریز به حساب: {amt1_rial_dotted} ریال"},
        )
        assert wh.status_code == 200
        assert wh.json()["matched"] is True
        assert wh.json()["order_id"] == o1["order_id"]

        # Verify wallet credits granted (1 CV + 3 edits, 1 SOP + 3 edits, 2 Recs + 3 edits)
        async with async_session_factory() as db:
            mem = await get_or_create_memory(db, "u_sms")
            w = get_wallet(mem)
            assert w == {"cv": 1, "cv_edits": 3, "sop": 1, "sop_edits": 3, "rec": 2, "rec_edits": 3}

        # 2. Expired (> 30 min) order is NOT auto-confirmed by SMS webhook
        o_old = (await client.post("/api/v1/payments/orders", json={"user_id": "u_expired"})).json()
        async with async_session_factory() as db:
            po = (await db.execute(select(PaymentOrder).where(PaymentOrder.id == o_old["order_id"]))).scalar_one()
            po.created_at = datetime.now(timezone.utc) - timedelta(minutes=35)
            await db.commit()
        wh_old = await client.post(
            "/api/v1/payments/sms-webhook",
            headers={"X-SMS-Token": "sms-secret"},
            json={"sender": "BlueBank", "text": f"واریز {o_old['payable_amount_toman'] * 10} ریال"},
        )
        assert wh_old.status_code == 200
        assert wh_old.json()["matched"] is False

        # 3. Manual Admin API confirmation works even after 30m and grants wallet credits
        o2 = (await client.post("/api/v1/payments/orders", json={"user_id": "u_admin"})).json()
        assert (await client.get("/api/v1/payments/pending", headers={"X-Admin-Token": "wrong"})).status_code == 401
        pend = await client.get("/api/v1/payments/pending", headers={"X-Admin-Token": "admin-secret"})
        assert any(r["order_id"] == o2["order_id"] for r in pend.json()["orders"])

        conf = await client.post(f"/api/v1/payments/{o2['order_id']}/confirm", headers={"X-Admin-Token": "admin-secret"})
        assert conf.status_code == 200
        assert conf.json()["status"] == "confirmed"
        assert conf.json()["confirmation_source"] == "admin_api"

        # 4. Individual plans: sop_edits (450k) & new_rec (900k) grant exact plan credits
        o3 = (await client.post("/api/v1/payments/orders", json={"user_id": "u_addon", "plan_name": "sop_edits"})).json()
        assert o3["base_amount_toman"] == 450_000 and o3["payable_amount_toman"] > 450_000
        assert (await client.post(f"/api/v1/payments/{o3['order_id']}/confirm", headers={"X-Admin-Token": "admin-secret"})).status_code == 200

        o4 = (await client.post("/api/v1/payments/orders", json={"user_id": "u_addon", "plan_name": "new_rec"})).json()
        assert o4["base_amount_toman"] == 900_000 and o4["payable_amount_toman"] > 900_000
        assert (await client.post(f"/api/v1/payments/{o4['order_id']}/confirm", headers={"X-Admin-Token": "admin-secret"})).status_code == 200

        async with async_session_factory() as db:
            mem_addon = await get_or_create_memory(db, "u_addon")
            w_addon = get_wallet(mem_addon)
            assert w_addon == {"cv": 0, "cv_edits": 0, "sop": 0, "sop_edits": 3, "rec": 1, "rec_edits": 3}


@pytest.mark.asyncio
async def test_channel_membership_gate() -> None:
    from types import SimpleNamespace
    from app.bot.bot import _is_channel_member, channel_join_keyboard

    class _FakeBot:
        def __init__(self, status: str) -> None:
            self._status = status

        async def get_chat_member(self, chat_id: str, user_id: int):
            _ = (chat_id, user_id)
            return SimpleNamespace(status=self._status)

    assert await _is_channel_member(_FakeBot("member"), 123) is True
    assert await _is_channel_member(_FakeBot("administrator"), 123) is True
    assert await _is_channel_member(_FakeBot("left"), 123) is False
    assert await _is_channel_member(_FakeBot("kicked"), 123) is False
    kb = channel_join_keyboard("fa")
    assert kb.inline_keyboard[0][0].url == "https://t.me/applify_news"
    assert kb.inline_keyboard[1][0].callback_data == "channel:verify"


@pytest.mark.asyncio
async def test_wallet_and_saved_docs_survive_fact_updates_and_cv_reupload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import settings
    from app.db.session import async_session_factory, init_db
    from app.schemas.facts import SOPInputs, VerifiedFactBank
    from app.services.memory.store import (
        get_latest_document_draft,
        get_or_create_memory,
        save_document_draft,
        upsert_fact_slice,
    )
    from app.services.payments.card_to_card import consume_wallet_credit_db, get_wallet_db, grant_plan_credits_db

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    await init_db()

    uid = "u_persist_1"
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, uid)
        await grant_plan_credits_db(db, uid, "pro")
        await save_document_draft(
            db,
            uid,
            "cv",
            {"full_name": "Sara Alavi", "sections": [{"heading": "Education", "items": [{"title": "BSc CS"}]}]},
            extra={"stem": "Sara_Alavi", "page_sz": "a4", "tgt_pages": 1},
        )
        await db.commit()

        # Routine SOP slice update must not disturb wallet or saved CV draft
        upsert_fact_slice(mem, "sop_inputs", SOPInputs(core_question="Distributed ML systems"))
        await db.commit()

        # Full CV re-upload replacing mem.fact_bank must also preserve UserWallet and UserDocumentDraft
        mem.fact_bank = VerifiedFactBank().model_dump()
        await db.commit()

        w = await get_wallet_db(db, uid)
        assert w == {"cv": 1, "cv_edits": 3, "sop": 1, "sop_edits": 3, "rec": 2, "rec_edits": 3}
        draft = await get_latest_document_draft(db, uid, "cv")
        assert draft is not None
        assert draft.doc_dict["full_name"] == "Sara Alavi"
        assert await consume_wallet_credit_db(db, uid, "cv_edits") is True
        w_after = await get_wallet_db(db, uid)
        assert w_after["cv_edits"] == 2


@pytest.mark.asyncio
async def test_new_sop_resets_previous_sop_inputs_and_edit_failure_does_not_charge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace
    from app.bot.bot import cb_start_sop
    from app.core.config import settings
    from app.db.session import async_session_factory, init_db
    from app.schemas.facts import EducationEntry, ProjectEntry, SOPInputs, VerifiedFactBank
    from app.services.cv.enhancer import _build_deterministic_cv, apply_user_doc_edit
    from app.services.memory.store import get_or_create_memory, upsert_fact_slice
    from app.services.payments.card_to_card import get_wallet_db, grant_plan_credits_db

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "openai_api_key", "")
    monkeypatch.setattr(settings, "gemini_api_key", "")
    await init_db()

    uid = "u_sop_reset_1"
    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, uid)
        bank = VerifiedFactBank(
            education=[EducationEntry(degree="BSc CS", university="Sharif University")],
            projects=[ProjectEntry(title="RAG Pipeline", verified_outcome="Built vector index and evaluation harness.")],
            skills=["Python", "PyTorch"],
            sop_inputs=SOPInputs(core_question="Old University Q", selected_courses_labs=["Old Prof Lab"]),
        )
        mem.fact_bank = bank.model_dump()
        await grant_plan_credits_db(db, uid, "cv_edits")
        await db.commit()

    class _FakeMsg:
        def __init__(self) -> None:
            self.sent: list[str] = []

        async def answer(self, text: str, reply_markup=None):
            _ = reply_markup
            self.sent.append(text)

    class _FakeCallback:
        def __init__(self, user_id: str) -> None:
            self.from_user = SimpleNamespace(id=int(user_id) if user_id.isdigit() else 999001)
            self.data = "flow:sop"
            self.message = _FakeMsg()

        async def answer(self, *args, **kwargs) -> None:
            return None

    cb = _FakeCallback("999001")
    async with async_session_factory() as db:
        mem2 = await get_or_create_memory(db, "999001")
        mem2.fact_bank = VerifiedFactBank(
            education=[EducationEntry(degree="BSc CS", university="Sharif University")],
            projects=[ProjectEntry(title="RAG Pipeline", verified_outcome="Built vector index and evaluation harness.")],
            skills=["Python", "PyTorch"],
            sop_inputs=SOPInputs(core_question="Old University Q", selected_courses_labs=["Old Prof Lab"]),
        ).model_dump()
        await grant_plan_credits_db(db, "999001", "cv_edits")
        await db.commit()

    await cb_start_sop(cb)  # type: ignore[arg-type]

    async with async_session_factory() as db:
        mem_after = await get_or_create_memory(db, "999001")
        bank_after = VerifiedFactBank.model_validate(mem_after.fact_bank or {})
        assert bank_after.sop_inputs.core_question == ""
        assert bank_after.sop_inputs.selected_courses_labs == []
        # Edit failure / offline mode returns changed=False and keeps wallet credits intact
        edited_doc, changed = await apply_user_doc_edit({"full_name": "Test"}, "Change title", user_id="999001", doc_type="cv")
        assert changed is False
        assert edited_doc == {"full_name": "Test"}
        assert (await get_wallet_db(db, "999001"))["cv_edits"] == 3

        # Deterministic CV fallback preserves Education, Projects, and Skills
        det_cv = _build_deterministic_cv(bank_after, "test@example.com")
        titles = [s.title for s in det_cv.sections]
        assert "Education" in titles
        assert "Projects & Technical Work" in titles
        assert "Skills & Languages" in titles


@pytest.mark.asyncio
async def test_empty_sop_body_rejected_and_doc_stats_requires_words(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from app.services.sop import service as sop_service

    empty_ed = InProcessDocEditor()
    assert empty_ed.stats().is_clean is False

    class _NoOpAgent:
        async def run(self, *_args, **_kwargs):
            return SimpleNamespace(
                output="Draft completed",
                usage=SimpleNamespace(input_tokens=10, output_tokens=5),
            )

    monkeypatch.setattr(sop_service, "create_sop_agent", lambda _m=None: _NoOpAgent())
    with pytest.raises(RuntimeError, match="empty or incomplete body"):
        await sop_service.generate_sop_document("Applicant: Sara", {"name": "Sara"}, user_id="u_empty_sop")


def test_cv_parser_role_bullets_inline_skills_and_fallback_work_awards() -> None:
    from app.services.cv.enhancer import _build_deterministic_cv
    from app.services.cv.parser import parse_cv_deterministic

    raw = (
        "Mina Karimi\n"
        "mina@example.com\n"
        "Work Experience\n"
        "ML Engineer, Rayan Tech\n"
        "- Built distributed RAG indexer\n"
        "- Cut retrieval latency by 35%\n"
        "Awards\n"
        "1st Place National AI Olympiad\n"
        "Skills: Python, PyTorch, SQL\n"
    ).encode("utf-8")

    bank, _ = parse_cv_deterministic(raw, "cv.txt")
    assert len(bank.work_experience) == 1
    assert bank.work_experience[0].role == "ML Engineer, Rayan Tech"
    assert len(bank.work_experience[0].bullets) == 2
    assert bank.skills == ["Python", "PyTorch", "SQL"]
    assert bank.awards == ["1st Place National AI Olympiad"]

    det = _build_deterministic_cv(bank, "mina@example.com")
    titles = [s.title for s in det.sections]
    assert "Research & Engineering Experience" in titles
    assert "Honors & Awards" in titles
    assert "Skills & Languages" in titles


@pytest.mark.asyncio
async def test_persian_cache_keys_and_economics_query_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings
    from app.services.search.program_finder import _improve_programme_queries
    from app.services.search.university_research import make_cache_key

    k1 = make_cache_key("Iran", "دانشگاه تهران", ["MSc"])
    k2 = make_cache_key("Iran", "دانشگاه کردستان", ["MSc"])
    assert k1 != k2

    monkeypatch.setattr(settings, "openai_api_key", "")
    monkeypatch.setattr(settings, "gemini_api_key", "")
    _, pref_en, q1, q2 = await _improve_programme_queries("University of Tehran", "Iran", "اقتصاد", "MSc", "u_fa")
    assert "اقتصاد" in pref_en
    assert "اقتصاد" in q1
    assert "artificial intelligence" not in q1.lower()
    assert "computer science" not in q2.lower()


def test_docx_pdf_parity_grouping_and_rec_email(tmp_path: Path) -> None:
    from docx import Document as DocxDocument
    from app.services.rendering.docx_renderer import render_document_docx, render_recommendation_docx, verify_docx_pdf_parity
    from app.services.rendering.pdf_renderer import render_document_pdf

    sop_doc = {
        "metadata": {
            "name": "Dara Moradi",
            "contact": "dara@example.com",
            "title": "Statement of Purpose",
            "recipient": "Admissions Committee",
            "salutation": "Dear Admissions Committee,",
            "signoff": "Sincerely,",
            "signature": "Dara Moradi",
        },
        "section_order": ["p1", "p2"],
        "sections": {
            "p1": ["Sentence one with enough words to validate body rendering.", "Sentence two in paragraph one."],
            "p2": ["Sentence three opens paragraph two cleanly.", "Sentence four closes paragraph two."],
        },
    }
    out_docx = tmp_path / "sop.docx"
    out_pdf = tmp_path / "sop.pdf"
    render_document_docx(sop_doc, out_docx)
    pdf_res = render_document_pdf(sop_doc, out_pdf)
    assert pdf_res.is_valid is True

    d = DocxDocument(str(out_docx))
    body_paras = [p.text for p in d.paragraphs if "Sentence" in p.text]
    assert len(body_paras) == 2

    ok, missing = verify_docx_pdf_parity(out_docx, out_pdf, ["Dara Moradi", "Sentence one", "Sentence four"])
    assert ok is True, f"Unexpected missing parity items: {missing}"

    rec_doc = {
        "metadata": {
            "uni_name": "University of Kurdistan",
            "uni_location": "Sanandaj, Iran",
            "uni_domain": "uok.ac.ir",
            "name": "Dr. Sadegh Sulaimany",
            "contact": "Associate Professor, Department of Computer Engineering",
            "prof_email": "s.sulaimany@uok.ac.ir",
            "title": "Letter of Recommendation for Dara Moradi",
        },
        "section_order": ["salutation", "p1", "closing"],
        "sections": {
            "salutation": ["Dear Admissions Committee,"],
            "p1": ["Dara ranked top in my algorithms course and delivered strong research software during his undergraduate studies."],
            "closing": ["Sincerely,"],
        },
    }
    rec_docx = tmp_path / "rec.docx"
    rec_pdf = tmp_path / "rec.pdf"
    render_recommendation_docx(rec_doc, rec_docx)
    render_document_pdf(rec_doc, rec_pdf)
    ok_rec, missing_rec = verify_docx_pdf_parity(rec_docx, rec_pdf, ["Dr. Sadegh Sulaimany", "s.sulaimany@uok.ac.ir"])
    assert ok_rec is True, f"Recommendation parity mismatch: {missing_rec}"


@pytest.mark.asyncio
async def test_openalex_affiliation_filter_email_fail_closed_and_gap_humanizer(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx
    from app.bot.bot import _humanize_gap_question
    from app.core.config import settings
    from app.services.recommender import prof_lookup
    from app.services.search.router import OpenAlexBackend

    class _FakeResp:
        def __init__(self, payload: dict) -> None:
            self._payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return self._payload

    class _FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url: str, params=None):
            _ = params
            if "institutions" in url:
                return _FakeResp({"results": [{"id": "https://openalex.org/I123"}]})
            return _FakeResp(
                {
                    "results": [
                        {
                            "title": "Joint Neural Retrieval Study",
                            "publication_year": 2024,
                            "doi": "10.1000/test",
                            "authorships": [
                                {"author": {"display_name": "Outside Coauthor"}, "institutions": [{"id": "https://openalex.org/I999"}]},
                                {"author": {"display_name": "Home Professor"}, "institutions": [{"id": "https://openalex.org/I123"}]},
                            ],
                        }
                    ]
                }
            )

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    oa = OpenAlexBackend()
    out = await oa.search_authors_and_works("Target Uni", "retrieval", max_results=5)
    names = [p["name"] for p in out["professors"]]
    assert names == ["Home Professor"]

    # validate_professor_email fails closed (False) when LLM call raises
    monkeypatch.setattr(settings, "openai_api_key", "sk-test")

    class _BoomAgent:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def run(self, *_args, **_kwargs):
            raise RuntimeError("provider unavailable")

    monkeypatch.setattr(prof_lookup, "Agent", _BoomAgent)
    valid = await prof_lookup.validate_professor_email("s.sulaimany@uok.ac.ir", "Sadegh Sulaimany", "UoK", "uok.ac.ir")
    assert valid is False

    # _humanize_gap_question translates internal field IDs
    q_gpa = _humanize_gap_question("gpa_and_rank", "en")
    q_links = _humanize_gap_question("public_links", "fa")
    assert "GPA" in q_gpa and q_gpa != "gpa_and_rank"
    assert "گیت‌هاب" in q_links and q_links != "public_links"


def test_sop_persian_quality_and_goal_presets() -> None:
    from app.bot.bot import _SOP_GOAL_PRESETS, _SOP_QUALITY_PRESETS, _sop_fit_keyboard, _sop_goal_keyboard

    assert len(_SOP_QUALITY_PRESETS) == 9
    assert len(_SOP_GOAL_PRESETS) == 8
    fit_kb = _sop_fit_keyboard("fa", [0, 3])
    assert any("تایید (2/۵)" in b.text for row in fit_kb.inline_keyboard for b in row)
    goal_kb = _sop_goal_keyboard("fa")
    goal_cbs = [b.callback_data for row in goal_kb.inline_keyboard for b in row]
    assert "sop_goal:pick:0" in goal_cbs and "sop_goal:pick:7" in goal_cbs




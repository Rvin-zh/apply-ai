import io
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient
from pypdf import PdfReader
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from app.bot.bot import cb_set_lang, cb_ta_branch, cb_volunteer_branch
from app.core.config import settings
from app.db.models import UniversityKnowledge
from app.db.session import async_session_factory, init_db
from app.main import app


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


@pytest.mark.asyncio
async def test_e2e_fastapi_pipeline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    await init_db()

    # Mock external university research so E2E is deterministic & offline
    async def _fake_research(session, country, university, degrees, **_kwargs):
        from sqlalchemy import select

        key = "netherlands:tu-delft:msc-computer-science"
        uni = (await session.execute(select(UniversityKnowledge).where(UniversityKnowledge.cache_key == key))).scalar_one_or_none()
        if uni is None:
            uni = UniversityKnowledge(
                cache_key=key,
                country=country,
                university_name=university,
                university_slug="tu-delft",
                degrees=degrees,
                courses=["Information Retrieval", "Machine Learning"],
                labs=["Web Information Systems Lab"],
                professors=[{"name": "Dr. Claudia Hauff", "topic": "Information Retrieval"}],
                logo_verified=False,
            )
            session.add(uni)
            await session.commit()
        return uni

    monkeypatch.setattr("app.api.routes.research_university_profile", _fake_research)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/v1/health")).status_code == 200

        res = await client.post(
            "/api/v1/targets/research",
            json={"user_id": "e2e_user", "country": "Netherlands", "university": "TU Delft", "degrees": ["MSc Computer Science"]},
        )
        assert res.status_code == 200
        assert "Information Retrieval" in res.json()["courses"]

        cv_resp = await client.post(
            "/api/v1/cv/parse",
            data={"user_id": "e2e_user"},
            files={"file": ("cv.pdf", _make_pdf_cv(), "application/pdf")},
        )
        assert cv_resp.status_code == 200
        assert cv_resp.json()["fact_bank"]["identity"]["email"] == "arvin@example.com"

        sop_resp = await client.post(
            "/api/v1/drafts/sop",
            json={
                "user_id": "e2e_user",
                "draft_override": {
                    "sections": {
                        "p1": [
                            (
                                "I built a retrieval system for my thesis.",
                                "I built and benchmarked a hybrid retrieval pipeline for my Bachelor thesis.",
                            ),
                            (
                                "Dr. Hauff studies search.",
                                "Dr. Hauff's work on search evaluation raises a specific question I want to test.",
                            ),
                        ]
                    }
                },
            },
        )
        assert sop_resp.status_code == 200
        assert sop_resp.json()["stats"]["is_clean"] is True

        rec_resp = await client.post(
            "/api/v1/drafts/recommendation",
            json={
                "user_id": "e2e_user",
                "draft_override": {
                    "sections": {
                        "p1": [
                            (
                                "He was a TA in my class.",
                                "Arvin served as a Teaching Assistant for Data Structures and graded weekly labs.",
                            )
                        ]
                    }
                },
            },
        )
        assert rec_resp.status_code == 200

        eval_resp = await client.post(
            "/api/v1/evaluate",
            json={
                "user_id": "e2e_user",
                "sop_text": sop_resp.json()["text"] + " " + "word " * 120,
                "rec_text": rec_resp.json()["text"] + " " + "word " * 80,
            },
        )
        assert eval_resp.status_code == 200
        assert eval_resp.json()["alignment"]["total_score"] >= 30
        assert eval_resp.json()["cross_doc_coverage"]["is_consistent"] is True

        pdf_resp = await client.post(
            "/api/v1/render/pdf",
            json={"user_id": "e2e_user", "doc_dict": sop_resp.json()["doc"], "page_size": "a4"},
        )
        assert pdf_resp.status_code == 200
        assert pdf_resp.content.startswith(b"%PDF")

        out_path = tmp_path / "check.pdf"
        out_path.write_bytes(pdf_resp.content)
        reader = PdfReader(str(out_path))
        assert len(reader.pages) == 1
        extracted = reader.pages[0].extract_text()
        assert "evaluation" in extracted  # verifies intact 'ti'


@pytest.mark.asyncio
async def test_e2e_telegram_bot_bilingual_flow() -> None:
    await init_db()

    def _make_callback(data: str, uid: int = 999):
        cb = MagicMock()
        cb.data = data
        cb.from_user = MagicMock(id=uid)
        cb.message = MagicMock()
        cb.message.edit_text = AsyncMock()
        cb.answer = AsyncMock()
        return cb

    cb1 = _make_callback("lang:fa")
    await cb_set_lang(cb1)
    assert "فارسی" in cb1.message.edit_text.call_args[0][0]

    cb2 = _make_callback("ta:yes")
    await cb_ta_branch(cb2)
    assert "جزئیات TA" in cb2.message.edit_text.call_args[0][0]

    cb3 = _make_callback("vol:no")
    await cb_volunteer_branch(cb3)
    assert "تکمیل و تقویت رزومه" in cb3.message.edit_text.call_args[0][0]

    async with async_session_factory() as db:
        from app.services.memory.store import get_or_create_memory

        mem = await get_or_create_memory(db, "999")
        assert mem.lang == "fa"
        assert mem.fact_bank["ta_experience"]["has_ta"] is True
        assert mem.fact_bank["volunteer_work"]["has_volunteer"] is False


@pytest.mark.asyncio
async def test_e2e_build_cv_from_scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.bot.bot import _user_has_cv, cb_cv_flow, cb_render_cv, handle_text_step
    from app.schemas.facts import VerifiedFactBank
    from app.services.memory.store import get_or_create_memory

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    await init_db()
    uid = 7771

    def _make_cb(data: str):
        cb = MagicMock()
        cb.data = data
        cb.from_user = MagicMock(id=uid)
        cb.message = MagicMock()
        cb.message.edit_text = AsyncMock()
        cb.message.answer = AsyncMock(return_value=MagicMock(delete=AsyncMock()))
        cb.message.answer_document = AsyncMock()
        cb.answer = AsyncMock()
        return cb

    def _make_msg(text: str):
        msg = MagicMock()
        msg.from_user = MagicMock(id=uid)
        msg.text = text
        msg.answer = AsyncMock(return_value=MagicMock(edit_text=AsyncMock(), delete=AsyncMock()))
        return msg

    await cb_set_lang(_make_cb("lang:fa"))

    cb_start_scratch = _make_cb("cv_flow:scratch")
    await cb_cv_flow(cb_start_scratch)
    assert "اطلاعات هویتی" in cb_start_scratch.message.edit_text.call_args[0][0]

    m1 = _make_msg("Arvin Zaheri, arvin@example.com, Tehran, +98 912 000 0000")
    await handle_text_step(m1)
    assert "تحصیلات" in m1.answer.call_args[0][0]

    m2 = _make_msg("BSc Computer Engineering, University of Kurdistan, 2024, GPA 18.97/20, Thesis: RAG for Persian QA")
    await handle_text_step(m2)
    assert "مهارت‌ها" in m2.answer.call_args[0][0]

    m3 = _make_msg("Python, PyTorch, FastAPI | English (IELTS 7.5)")
    await handle_text_step(m3)
    assert "پروژه‌ها" in m3.answer.call_args[0][0]

    m4 = _make_msg("RAG QA System (Python, FastAPI) - improved retrieval by 18%")
    await handle_text_step(m4)
    assert "دستیار آموزشی" in m4.answer.call_args[0][0]

    await cb_ta_branch(_make_cb("ta:no"))
    await cb_volunteer_branch(_make_cb("vol:no"))

    # Missing github link -> asks gpa_links; send github -> score card
    m_links = _make_msg("github.com/arvin")
    await handle_text_step(m_links)
    assert m_links.answer.called

    async with async_session_factory() as db:
        mem = await get_or_create_memory(db, str(uid))
        bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
        assert mem.current_step == "ready_to_render"
        assert _user_has_cv(bank) is True
        assert bank.identity.full_name == "Arvin Zaheri"
        assert bank.education[0].university == "University of Kurdistan"
        assert bank.education[0].gpa == "18.97"
        assert "Python" in bank.skills
        assert len(bank.projects) == 1

    cb_pdf = _make_cb("render:cv")
    await cb_render_cv(cb_pdf)
    assert cb_pdf.message.answer_document.call_count == 2
    sent_pdf = cb_pdf.message.answer_document.call_args_list[0][0][0]
    sent_docx = cb_pdf.message.answer_document.call_args_list[1][0][0]
    assert sent_pdf.filename == "CV_Arvin_Zaheri.pdf"
    assert sent_docx.filename == "CV_Arvin_Zaheri.docx"

    pdf_bytes = sent_pdf.data
    assert pdf_bytes.startswith(b"%PDF")
    out_pdf = tmp_path / "scratch_cv.pdf"
    out_pdf.write_bytes(pdf_bytes)
    text = "\n".join(p.extract_text() for p in PdfReader(str(out_pdf)).pages)
    assert "Arvin Zaheri" in text
    assert "University of Kurdistan" in text
    assert "18.97/20" in text
    assert "Python" in text
    assert "RAG QA System" in text

    from docx import Document as DocxDocument

    docx_doc = DocxDocument(io.BytesIO(sent_docx.data))
    docx_text = "\n".join(p.text for p in docx_doc.paragraphs)
    assert "Arvin Zaheri" in docx_text
    assert "University of Kurdistan" in docx_text

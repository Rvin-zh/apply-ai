import asyncio
import re
from typing import Optional

from pydantic import BaseModel, Field
from pydantic_ai import Agent

from app.core.config import settings
from app.core.cost_control import cost_tracker
from app.db.models import UniversityKnowledge
from app.schemas.facts import VerifiedFactBank


class AlignmentReport(BaseModel):
    total_score: int = Field(ge=0, le=100)
    lexical_score: int = Field(ge=0, le=40)
    rubric_score: int = Field(ge=0, le=60)
    strong_points: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    detailed_explanation: str = ""
    improvement_questions: list[str] = Field(default_factory=list)


class CrossDocReport(BaseModel):
    is_consistent: bool
    warnings: list[str] = Field(default_factory=list)
    sop_covers_program_fit: bool
    rec_corroborates_evidence: bool


def score_alignment_deterministic(
    bank: VerifiedFactBank,
    uni: Optional[UniversityKnowledge],
    sop_text: str = "",
    lang: str = "en",
) -> AlignmentReport:
    """Fast deterministic baseline scorer (0-100) with localized EN/FA explanations."""
    fa = lang == "fa"
    strong: list[str] = []
    gaps: list[str] = []

    target_tokens: set[str] = set()
    if uni is not None:
        for item in [*(uni.courses or []), *(uni.labs or []), *(uni.degrees or [])]:
            target_tokens.update(re.findall(r"[a-z]{3,}", str(item).lower()))
        for prof in uni.professors or []:
            target_tokens.update(re.findall(r"[a-z]{3,}", str(prof.get("name", "")).lower()))

    user_corpus = " ".join(
        [
            " ".join(bank.skills),
            " ".join(p.title + " " + p.verified_outcome for p in bank.projects),
            " ".join(e.major + " " + e.thesis_title for e in bank.education),
            sop_text,
        ]
    ).lower()
    user_tokens = set(re.findall(r"[a-z]{3,}", user_corpus))

    if target_tokens:
        overlap = len(target_tokens & user_tokens)
        lexical_score = min(40, int(round((overlap / max(5, len(target_tokens) * 0.35)) * 40)))
    else:
        lexical_score = 20 if bank.skills else 10

    rubric_score = 0
    if bank.education and bank.education[0].gpa:
        rubric_score += 15
        strong.append(
            f"معدل تاییدشده ({bank.education[0].gpa}/{bank.education[0].scale})"
            if fa
            else f"Verified GPA ({bank.education[0].gpa}/{bank.education[0].scale})"
        )
    else:
        gaps.append("معدل دقیق و مقیاس نمره را وارد کنید (۱۵+ امتیاز)" if fa else "Add exact GPA and grading scale (+15 pts)")

    if bank.projects:
        rubric_score += 15
        strong.append(f"{len(bank.projects)} پروژه ثبت‌شده" if fa else f"{len(bank.projects)} documented project(s)")
    else:
        gaps.append("۱ تا ۲ پروژه فنی با خروجی قابل سنجش اضافه کنید (۱۵+ امتیاز)" if fa else "Add 1-2 technical projects with verified outcomes (+15 pts)")

    if bank.ta_experience.has_ta:
        rubric_score += 10
        strong.append("سابقه دستیار آموزشی (TA)" if fa else "Teaching Assistant (TA) experience")

    if bank.identity.github or bank.publications:
        rubric_score += 10
        strong.append("لینک کد عمومی (GitHub) یا مقاله" if fa else "Public code or publication proof")
    else:
        gaps.append("لینک گیت‌هاب یا مقاله علمی اضافه کنید (۱۰+ امتیاز)" if fa else "Add public GitHub or paper link (+10 pts)")

    if sop_text:
        if uni and any(p.get("name", "").split()[-1].lower() in sop_text.lower() for p in (uni.professors or []) if p.get("name")):
            rubric_score += 10
            strong.append("اشاره دقیق به اساتید هدف در SOP" if fa else "SOP references target professor(s)")
        else:
            gaps.append("SOP را به ۱ تا ۲ استاد یا آزمایشگاه هدف وصل کنید (۱۰+ امتیاز)" if fa else "Connect SOP to 1-2 target professors or labs (+10 pts)")
    else:
        gaps.append("انگیزه‌نامه (SOP) را بنویسید تا هم‌راستایی کامل محاسبه شود (۱۰+ امتیاز)" if fa else "Draft your SOP to unlock full professor/lab alignment (+10 pts)")

    total = min(100, lexical_score + rubric_score)
    return AlignmentReport(
        total_score=total,
        lexical_score=lexical_score,
        rubric_score=rubric_score,
        strong_points=strong,
        gaps=gaps,
    )


async def evaluate_cv_comprehensive(
    bank: VerifiedFactBank,
    uni: Optional[UniversityKnowledge],
    user_id: str,
    lang: str = "en",
    previous_score: Optional[float] = None,
    changes_made: list[str] | None = None,
) -> AlignmentReport:
    """
    Comprehensive LLM-powered evaluation explaining why the profile got its score,
    weak points, concrete improvement steps, and 1-5 compound questions to strengthen the CV.
    Falls back to deterministic scorer if no LLM key is configured.
    """
    baseline = score_alignment_deterministic(bank, uni, lang=lang)
    if not (settings.openai_api_key or settings.gemini_api_key):
        return baseline

    try:
        cost_tracker.check_budget(user_id)
        target_lang = "Persian (Farsi)" if lang == "fa" else "English"
        hdr = uni.header_details if uni and isinstance(uni.header_details, dict) else {}
        uni_ctx = (
            f"Target University: {uni.university_name} ({uni.country})\n"
            f"Target Programme(s): {uni.degrees}\n"
            f"Courses/Tracks Found: {uni.courses[:6]}\n"
            f"Labs/Research Topics: {uni.labs[:5]}\n"
            f"Professors: {uni.professors[:4]}\n"
            f"University Priorities & Admissions Metrics: {uni.priorities}\n"
            f"CV Requirements: {hdr.get('cv_requirements', [])}\n"
            f"SOP / Motivation Letter Requirements: {hdr.get('sop_requirements', [])}\n"
            f"Admission Requirements (GPA/Credits/Language): {hdr.get('admission_requirements', [])}"
            if uni
            else "Target: Graduate STEM program (evaluate on standard EU/North American MSc admissions metrics: GPA, research/thesis, relevant coursework, technical projects, TA/publications)."
        )
        model_name = settings.llm_reasoning_model if settings.openai_api_key else settings.llm_default_model
        agent = Agent(
            model_name,
            output_type=AlignmentReport,
            system_prompt=(
                f"You are a senior academic admissions reviewer. Write ALL explanations, strong_points, gaps, detailed_explanation, "
                f"and improvement_questions in {target_lang}.\n"
                "STYLE & READABILITY:\n"
                "- Keep each bullet in strong_points and gaps concise (1-2 short sentences max).\n"
                "- When writing in Persian, write natural, fluent Persian and avoid unnecessary English words (keep only exact proper nouns like TUM, GitHub, SQL, TOEFL).\n"
                "- Keep detailed_explanation to 3-4 clear, punchy sentences.\n"
                "CRITICAL: Read BOTH the structured VerifiedFactBank AND the full Raw CV Text carefully before scoring. "
                "Evaluate BOTH factual alignment AND how clearly/persuasively the CV is written against what the target university wants.\n"
                "NEVER claim coursework, thesis title, supervisor, GitHub links, or English scores are missing if they appear in the Raw CV Text.\n"
                "Calibrated Scoring Rubric (0-100 = lexical_score 0-40 + rubric_score 0-60):\n"
                "- lexical_score (0-40): alignment of coursework, thesis, projects, and stack with target program & labs.\n"
                "- rubric_score (0-60): GPA/class rank (up to 18), supervised thesis/research & public repos (up to 16), "
                "relevant engineering/AI projects & writing clarity (up to 14), TA/competitions/TOEFL-IELTS (up to 12).\n"
                "- Calibration anchor: A candidate with top-5% GPA (e.g. >=18.5/20 or rank 1st), TOEFL >=105, supervised thesis with public repo, "
                "relevant AI engineering, TA, and contest placements should score 82-95/100 when clearly written and aligned.\n"
                "In improvement_questions: generate EXACTLY 3 SHORT, SIMPLE, HYPER-PERSONALIZED questions (1 short sentence each, easy to answer in 1-2 lines). "
                "Each question MUST reference a SPECIFIC named project, role, or course from their CV (e.g. asking for a missing number, tool, or personal contribution). "
                "NEVER ask complicated multi-part questions or tell them to invent/build new projects."
            ),
        )
        raw_block = f"\n\nFull Raw CV Text:\n{bank.raw_cv_text}" if bank.raw_cv_text else ""
        changes_txt = f"\nApplied CV Upgrades:\n" + "\n".join(f"- {c}" for c in (changes_made or [])) if changes_made else ""
        prev_block = (
            f"\nPrevious Score Before User Optimization: {previous_score}/100.{changes_txt}\n"
            "CRITICAL: Evaluate the UPGRADED Structured FactBank (rewritten projects, work/research, thesis_summary, skills, and [OPTIMIZED ADDITIONS]) as the current CV. "
            "Do NOT penalize PDF-extraction line-order artifacts in Raw CV Text. "
            "Because the CV's technical clarity, bullet structure, and alignment with the target programme's courses/labs/requirements were upgraded, "
            "reward genuine improvements in BOTH lexical_score and rubric_score (typically +3 to +7 points over the previous score when upgrades are substantive, up to 98/100). "
            "In gaps, give only concrete, high-impact next actions (never complain about raw PDF text ordering)."
            if previous_score is not None
            else ""
        )
        structured_json = bank.model_dump_json(exclude={"raw_cv_text"})
        res = await asyncio.wait_for(agent.run(f"{uni_ctx}{prev_block}\n\nStructured FactBank:\n{structured_json}{raw_block}"), timeout=35.0)
        u = res.usage
        cost_tracker.record_usage(user_id, model_name, u.input_tokens or 0, u.output_tokens or 0)
        rep = res.output
        rep.total_score = max(0, min(100, rep.lexical_score + rep.rubric_score))
        return rep
    except Exception:
        return baseline


def check_cross_doc_coverage(
    bank: VerifiedFactBank,
    sop_text: str,
    rec_text: str,
) -> CrossDocReport:
    """Verify SOP and Recommendation Letter corroborate each other without contradiction or admin leaks."""
    warnings: list[str] = []

    if re.search(r"\btransferred credits\b|\bwithdrew\b", sop_text, re.IGNORECASE):
        warnings.append("Administrative history (transferred credits/withdrawal) must stay out of the SOP.")

    if bank.education and bank.education[0].gpa:
        gpa = bank.education[0].gpa
        for m in re.findall(r"\b\d{1,2}\.\d{1,2}\s*/\s*\d{1,2}\b", sop_text + " " + rec_text):
            if gpa not in m:
                warnings.append(f"Potential GPA mismatch detected: {m} vs verified {gpa}.")

    sop_ok = len(sop_text.split()) >= 120
    rec_ok = len(rec_text.split()) >= 80
    if bank.ta_experience.has_ta and "teach" not in rec_text.lower() and "ta" not in rec_text.lower():
        warnings.append("Recommendation letter does not mention applicant's TA experience.")

    return CrossDocReport(
        is_consistent=len(warnings) == 0,
        warnings=warnings,
        sop_covers_program_fit=sop_ok,
        rec_corroborates_evidence=rec_ok,
    )

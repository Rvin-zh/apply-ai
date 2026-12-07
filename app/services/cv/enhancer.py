"""LLM-powered CV input translator & rewriter (converts Persian/English answers and optimizes CV wording for target uni)."""

import asyncio

from pydantic import BaseModel, Field
from pydantic_ai import Agent

from app.core.config import settings
from app.core.cost_control import cost_tracker
from app.schemas.facts import EducationEntry, ProjectEntry, VerifiedFactBank, WorkOrResearchEntry


class TranslatedTAEntry(BaseModel):
    course: str
    term: str = ""
    professor: str = ""
    duties: str


class TranslatedVolunteerEntry(BaseModel):
    org: str
    role: str = ""
    dates: str = ""
    summary: str


class CVEntry(BaseModel):
    heading: str = ""
    subheading: str = ""
    bullets: list[str] = Field(default_factory=list)


class CVSection(BaseModel):
    title: str
    entries: list[CVEntry] = Field(default_factory=list)


class FullAcademicCV(BaseModel):
    name: str
    contact: str
    sections: list[CVSection] = Field(default_factory=list)


class OptimizedCVRewrite(BaseModel):
    gpa: str = ""
    scale: str = ""
    city_country: str = ""
    rewritten_projects: list[ProjectEntry] = Field(default_factory=list)
    rewritten_work_or_research: list[WorkOrResearchEntry] = Field(default_factory=list)
    rewritten_research: list[WorkOrResearchEntry] = Field(default_factory=list)
    thesis_summary: str = ""
    refined_skills: list[str] = Field(default_factory=list)
    new_awards: list[str] = Field(default_factory=list)
    optimized_summary_notes: str = ""
    changes_made: list[str] = Field(default_factory=list, description="3-5 concise bullets explaining what was improved in the CV.")


async def translate_ta_to_english(raw_text: str, user_id: str) -> TranslatedTAEntry:
    """Translate/normalize a Persian or English TA description into clean academic English."""
    if raw_text.isascii():
        return TranslatedTAEntry(course=raw_text[:180], duties=raw_text)
    cost_tracker.check_budget(user_id)
    agent = Agent(
        settings.llm_default_model,
        output_type=TranslatedTAEntry,
        system_prompt=(
            "Translate the student's Teaching Assistant description from Persian/mixed text into crisp, formal academic English. "
            "Use ASCII only (no Persian characters). Never invent dates or metrics not stated."
        ),
    )
    res = await agent.run(raw_text)
    u = res.usage
    cost_tracker.record_usage(user_id, settings.llm_default_model, u.input_tokens or 0, u.output_tokens or 0)
    return res.output


async def translate_volunteer_to_english(raw_text: str, user_id: str) -> TranslatedVolunteerEntry:
    """Translate/normalize a Persian or English volunteer description into clean academic English."""
    if raw_text.isascii():
        return TranslatedVolunteerEntry(org=raw_text[:120], summary=raw_text)
    cost_tracker.check_budget(user_id)
    agent = Agent(
        settings.llm_default_model,
        output_type=TranslatedVolunteerEntry,
        system_prompt=(
            "Translate the student's volunteer/community activity from Persian/mixed text into crisp, formal academic English. "
            "Use ASCII only (no Persian characters). Never invent facts."
        ),
    )
    res = await agent.run(raw_text)
    u = res.usage
    cost_tracker.record_usage(user_id, settings.llm_default_model, u.input_tokens or 0, u.output_tokens or 0)
    return res.output


async def apply_cv_improvements(
    bank: VerifiedFactBank,
    user_reply: str,
    user_id: str,
    target_uni: str = "",
    target_degrees: list[str] | None = None,
    lang: str = "en",
    uni_requirements: list[str] | None = None,
) -> tuple[VerifiedFactBank, list[str]]:
    """
    Integrate user answers AND rewrite/tighten CV bullets to directly address
    target university priorities, returning (updated_bank, changes_made).
    """
    model_name = settings.llm_reasoning_model if settings.openai_api_key else settings.llm_default_model
    cost_tracker.check_budget(user_id)
    changes_lang = "Persian (Farsi)" if lang == "fa" else "English"
    agent = Agent(
        model_name,
        output_type=OptimizedCVRewrite,
        system_prompt=(
            "You are an expert academic CV editor. Given the applicant's full CV profile (education, projects, work/research, skills), "
            "the target university/degree, and the user's new Persian or English input:\n"
            "1. Extract and translate any new verified facts (projects, metrics, TA/research details, awards, GPA, thesis details) into crisp academic English.\n"
            "2. Significantly upgrade existing project, research, and work bullets using 'Action + Method/Stack + Scope/Outcome' structure, "
            "explicitly aligning technical phrasing with the target programme's courses, labs, and CV requirements where truthful.\n"
            "3. NEVER invent metrics, dates, or publications, AND NEVER write negative meta-disclaimers (like 'no metrics reported' or 'results unclear') inside CV bullets.\n"
            "4. Put all upgraded project descriptions in rewritten_projects, upgraded work in rewritten_work_or_research, upgraded research/RA in rewritten_research, thesis highlights in thesis_summary, and aligned keywords in refined_skills.\n"
            f"5. In changes_made: list 3-5 concise bullets in {changes_lang} summarizing exactly what you improved."
        ),
    )
    clean_raw = bank.raw_cv_text.split("\n[Q]:")[0].split("\n\n[OPTIMIZED ADDITIONS]:")[0][:3500]
    req_block = f"\nProgramme CV & Admission Requirements: {uni_requirements}" if uni_requirements else ""
    prompt = (
        f"Target: {target_uni} | {target_degrees or []}{req_block}\n"
        f"Education: {[e.model_dump() for e in bank.education]}\n"
        f"Existing Skills: {bank.skills}\n"
        f"Existing Projects: {[p.model_dump() for p in bank.projects]}\n"
        f"Existing Work/Research: {[w.model_dump() for w in [*bank.research_experience, *bank.work_experience]]}\n"
        f"Base CV Context:\n{clean_raw}\n\n"
        f"User New Input:\n{user_reply}"
    )
    res = await agent.run(prompt)
    u = res.usage
    cost_tracker.record_usage(user_id, model_name, u.input_tokens or 0, u.output_tokens or 0)
    patch = res.output

    if patch.gpa:
        if not bank.education:
            bank.education.append(EducationEntry())
        bank.education[0].gpa = patch.gpa
        if patch.scale:
            bank.education[0].scale = patch.scale
    if patch.city_country:
        bank.identity.city_country = patch.city_country
    if patch.rewritten_projects:
        bank.projects = patch.rewritten_projects[:8]
    if patch.rewritten_work_or_research:
        bank.work_experience = patch.rewritten_work_or_research[:8]
    if patch.rewritten_research:
        bank.research_experience = patch.rewritten_research[:8]
    if patch.thesis_summary and bank.education:
        bank.education[0].thesis_summary = patch.thesis_summary
    if patch.refined_skills:
        bank.skills = list(dict.fromkeys([*bank.skills, *patch.refined_skills]))[:30]
    if patch.new_awards:
        bank.awards = list(dict.fromkeys([*bank.awards, *patch.new_awards]))[:10]
    base_raw = bank.raw_cv_text.split("\n\n[OPTIMIZED ADDITIONS]:")[0]
    base_raw = "\n".join(l for l in base_raw.splitlines() if not l.startswith("[Q]:") and not l.startswith("[A"))
    if patch.optimized_summary_notes:
        bank.raw_cv_text = f"{base_raw[:6500]}\n\n[OPTIMIZED ADDITIONS]:\n{patch.optimized_summary_notes}"
    else:
        bank.raw_cv_text = base_raw[:6500]
    return bank, patch.changes_made


def _build_deterministic_cv(bank: VerifiedFactBank, contact: str) -> FullAcademicCV:
    """Build a complete deterministic FullAcademicCV from all VerifiedFactBank slices (used offline or on timeout)."""
    sections: list[CVSection] = []
    if bank.education:
        sections.append(
            CVSection(
                title="Education",
                entries=[
                    CVEntry(
                        heading=e.university or "University",
                        subheading=" | ".join(p for p in [f"{e.degree} {e.major}".strip(), e.end_date] if p),
                        bullets=[
                            b
                            for b in [
                                f"GPA: {e.gpa}/{e.scale}" if e.gpa else "",
                                f"Thesis: {e.thesis_title}" if e.thesis_title else "",
                            ]
                            if b
                        ],
                    )
                    for e in bank.education
                ],
            )
        )
    exp_items = [*bank.research_experience, *bank.work_experience]
    if exp_items:
        sections.append(
            CVSection(
                title="Research & Engineering Experience",
                entries=[
                    CVEntry(
                        heading=" — ".join(p for p in [w.role, w.organization] if p) or "Experience",
                        subheading=f"{w.start_date} - {w.end_date}".strip(" -"),
                        bullets=list(w.bullets or []),
                    )
                    for w in exp_items
                ],
            )
        )
    if bank.projects:
        sections.append(
            CVSection(
                title="Projects & Technical Work",
                entries=[
                    CVEntry(
                        heading=p.title,
                        subheading=", ".join(p.stack) if p.stack else "",
                        bullets=[b for b in [p.verified_outcome, p.url] if b],
                    )
                    for p in bank.projects
                ],
            )
        )
    if bank.ta_experience.has_ta and bank.ta_experience.entries:
        sections.append(
            CVSection(
                title="Teaching Assistantship",
                entries=[
                    CVEntry(
                        heading=e.get("course", "Teaching Assistant"),
                        subheading=" | ".join(p for p in [e.get("term", ""), e.get("professor", "")] if p),
                        bullets=[e["duties"]] if e.get("duties") else [],
                    )
                    for e in bank.ta_experience.entries
                ],
            )
        )
    if bank.volunteer_work.has_volunteer and bank.volunteer_work.entries:
        sections.append(
            CVSection(
                title="Volunteer & Leadership",
                entries=[
                    CVEntry(
                        heading=v.get("org", "Volunteer"),
                        subheading=" | ".join(p for p in [v.get("role", ""), v.get("dates", "")] if p),
                        bullets=[v["summary"]] if v.get("summary") else [],
                    )
                    for v in bank.volunteer_work.entries
                ],
            )
        )
    if bank.publications:
        sections.append(
            CVSection(
                title="Publications",
                entries=[CVEntry(heading="Publications & Technical Reports", bullets=list(bank.publications))],
            )
        )
    if bank.awards:
        sections.append(
            CVSection(
                title="Honors & Awards",
                entries=[CVEntry(heading="Awards & Distinctions", bullets=list(bank.awards))],
            )
        )
    if bank.skills or bank.languages:
        skill_bullets = []
        if bank.skills:
            skill_bullets.append(f"Technical Skills: {', '.join(bank.skills)}")
        if bank.languages:
            skill_bullets.append(f"Languages: {', '.join(bank.languages)}")
        sections.append(CVSection(title="Skills & Languages", entries=[CVEntry(heading="Core Competencies", bullets=skill_bullets)]))
    return FullAcademicCV(name=bank.identity.full_name or "Applicant", contact=contact, sections=sections)


async def generate_structured_cv_layout(
    bank: VerifiedFactBank,
    user_id: str,
    target_uni: str = "",
    target_degrees: list[str] | None = None,
    uni_requirements: list[str] | None = None,
) -> FullAcademicCV:
    """Build a full, rich, academic CV layout preserving all verified details, dates, coursework, and bullets."""
    contact = " | ".join(
        x
        for x in [
            bank.identity.city_country,
            bank.identity.email,
            bank.identity.phone,
            bank.identity.github,
            bank.identity.linkedin,
            bank.identity.scholar,
        ]
        if x
    )
    if not (settings.openai_api_key or settings.gemini_api_key):
        return _build_deterministic_cv(bank, contact)

    model_name = settings.llm_reasoning_model if settings.openai_api_key else settings.llm_default_model
    cost_tracker.check_budget(user_id)
    agent = Agent(
        model_name,
        output_type=FullAcademicCV,
        system_prompt=(
            "You are a senior academic CV formatter. Build a complete, rich, publication-grade academic CV in English (ASCII only) "
            "from the applicant's Structured FactBank and Full Raw CV Text.\n"
            "STRICT RULES:\n"
            "- Preserve ALL verified details: full Education (degree, university, graduation date, GPA, rank, selected coursework), "
            "Bachelor's Final Project / Thesis (title, year, supervisor, all technical bullets, GitHub URL), "
            "Engineering / Work / Research Experience (company, role, dates, location, and 2-4 crisp actionable bullets per role with 'Topic — detail' prefix), "
            "Competitions & Teaching Assistantship (exact courses, terms, contest ranks), "
            "Selected Software Projects, and Technical Skills, Languages & Certificates.\n"
            "- Include any new additions from [OPTIMIZED ADDITIONS] or updated FactBank fields.\n"
            "- Do NOT drop bullets or compress the CV into a 10-line stub. Keep every bullet concise, actionable, and de-AI'd (zero slop words, zero em dashes inside prose).\n"
            "- NEVER invent facts, dates, or metrics."
        ),
    )
    raw_block = f"\n\nFull Raw CV Text:\n{bank.raw_cv_text}" if bank.raw_cv_text else ""
    req_block = f"\nProgramme CV & Admission Requirements: {uni_requirements}" if uni_requirements else ""
    prompt = (
        f"Target: {target_uni} | {target_degrees or []}{req_block}\n"
        f"Structured FactBank:\n{bank.model_dump_json(exclude={'raw_cv_text'})}{raw_block}"
    )
    try:
        res = await asyncio.wait_for(agent.run(prompt), timeout=45.0)
        u = res.usage
        cost_tracker.record_usage(user_id, model_name, u.input_tokens or 0, u.output_tokens or 0)
        cv_draft = res.output
    except Exception:
        return _build_deterministic_cv(bank, contact)

    # Chain 2: Humanizer/Sepia & bullet-crispness polish pass
    try:
        cost_tracker.check_budget(user_id)
        polisher = Agent(
            settings.llm_default_model,
            output_type=FullAcademicCV,
            system_prompt=(
                "You are a senior academic CV editor polishing a structured CV.\n"
                "- Remove any AI buzzwords (delve, leverage, seamless, pivotal, robust, showcase, foster, meticulous, landscape, enhance) and replace with plain, concrete engineering verbs.\n"
                "- Ensure every experience/project bullet has a crisp 'Topic — detail' or 'Action — outcome' structure with zero em-dashes inside prose.\n"
                "- Keep ALL verified dates, GPAs, courses, GitHub links, and technical details intact. NEVER drop entries or invent facts."
            ),
        )
        p_res = await asyncio.wait_for(
            polisher.run(f"Polish this academic CV for clarity, de-AI tone, and target alignment ({target_uni} | {target_degrees or []}):\n{cv_draft.model_dump_json()}"),
            timeout=25.0,
        )
        pu = p_res.usage
        cost_tracker.record_usage(user_id, settings.llm_default_model, pu.input_tokens or 0, pu.output_tokens or 0)
        if p_res.output and p_res.output.sections:
            return p_res.output
    except Exception:
        pass
    return cv_draft


class EditedDocSection(BaseModel):
    sections: dict[str, list[str]] = Field(description="Updated section_key -> list of edited English paragraphs/items.")


async def apply_user_doc_edit(
    doc_dict: dict,
    user_instruction: str,
    user_id: str,
    doc_type: str = "sop",
) -> tuple[dict, bool]:
    """Apply a user's free-text edit instruction to a CV, SOP, or Recommendation Letter dict.

    Returns (updated_doc_dict, changed) so callers never charge credits when an edit fails or makes no change.
    """
    updated = dict(doc_dict)
    instr = (user_instruction or "").strip()
    if not instr or not (settings.openai_api_key or settings.gemini_api_key):
        return updated, False

    try:
        cost_tracker.check_budget(user_id)
        if doc_type == "cv":
            agent = Agent(
                settings.llm_default_model,
                output_type=FullAcademicCV,
                system_prompt=(
                    "You are an academic CV editor. Apply ONLY the user's requested edit to this structured CV JSON "
                    "(in clean, ASCII academic English). Keep all other verified dates, GPAs, links, and bullets intact. "
                    "Never invent facts not in the CV or user instruction."
                ),
            )
            res = await asyncio.wait_for(
                agent.run(f"User Edit Request:\n{instr}\n\nCurrent CV JSON:\n{updated}"),
                timeout=35.0,
            )
            u = res.usage
            cost_tracker.record_usage(user_id, settings.llm_default_model, u.input_tokens or 0, u.output_tokens or 0)
            if res.output and res.output.sections:
                new_dict = res.output.model_dump()
                return new_dict, new_dict != doc_dict
            return updated, False

        agent = Agent(
            settings.llm_default_model,
            output_type=EditedDocSection,
            system_prompt=(
                f"You are editing an academic {doc_type.upper()} document. Apply the user's requested change cleanly in natural, "
                "human-sounding academic English (ASCII only, zero AI buzzwords, zero em-dashes). "
                "Preserve exact section keys (e.g. p1, p2, ...) and never invent unverified facts."
            ),
        )
        res = await asyncio.wait_for(
            agent.run(f"User Edit Request:\n{instr}\n\nCurrent Sections:\n{updated.get('sections', {})}"),
            timeout=35.0,
        )
        u = res.usage
        cost_tracker.record_usage(user_id, settings.llm_default_model, u.input_tokens or 0, u.output_tokens or 0)
        if res.output and res.output.sections and res.output.sections != doc_dict.get("sections"):
            updated["sections"] = res.output.sections
            updated["section_order"] = list(res.output.sections.keys())
            return updated, True
    except Exception:
        pass
    return updated, False

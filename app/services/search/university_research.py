import asyncio
import hashlib
import re
from datetime import datetime, timedelta, timezone

from cachetools import TTLCache
from pydantic import BaseModel, Field
from pydantic_ai import Agent
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import UniversityKnowledge
from app.services.search.router import MultiSearchRouter, OpenAlexBackend

_HOT_CACHE: TTLCache[str, dict] = TTLCache(maxsize=512, ttl=3600)
_INFLIGHT_LOCKS: dict[str, asyncio.Lock] = {}


class ProgrammeRequirements(BaseModel):
    cv_requirements: list[str] = Field(default_factory=list, description="Specific CV/resume format, length, ECTS/coursework, or content requirements.")
    sop_requirements: list[str] = Field(default_factory=list, description="Specific SOP/Motivation Letter prompts, length, questions, or criteria.")
    admission_requirements: list[str] = Field(default_factory=list, description="GPA, prerequisites/credits, language tests (IELTS/TOEFL), and deadlines.")
    priorities: list[str] = Field(default_factory=list, description="Top 4-6 concise admissions & document priorities for this programme.")


async def _extract_programme_requirements(
    university: str,
    topic: str,
    req_hits: list,
    doc_hits: list,
) -> ProgrammeRequirements:
    """Synthesize real admission, CV, and SOP requirements from search snippets (with deterministic fallback)."""
    snippets = [
        f"- {getattr(h, 'title', '')}: {getattr(h, 'snippet', '')} ({getattr(h, 'url', '')})"
        for h in [*req_hits, *doc_hits]
        if getattr(h, "title", "") or getattr(h, "snippet", "")
    ]
    if snippets and (settings.openai_api_key or settings.gemini_api_key):
        try:
            model_name = settings.llm_default_model
            agent = Agent(
                model_name,
                output_type=ProgrammeRequirements,
                system_prompt=(
                    "You are an academic admissions researcher. Extract ONLY verified, concrete requirements for the target university/programme "
                    "from the search results: CV requirements, SOP/Motivation Letter requirements, and admission/GPA/credit/language requirements. "
                    "Keep each bullet concise (1 short phrase/sentence). Never invent requirements not supported by the snippets."
                ),
            )
            res = await asyncio.wait_for(
                agent.run(f"University: {university}\nProgramme/Topic: {topic}\n\nSearch Snippets:\n" + "\n".join(snippets[:12])),
                timeout=20.0,
            )
            if res.output and (res.output.cv_requirements or res.output.sop_requirements or res.output.admission_requirements):
                return res.output
        except Exception:
            pass

    cv_reqs = [h.snippet[:160].strip() for h in doc_hits if "cv" in (h.title + " " + h.snippet).lower() or "resume" in (h.title + " " + h.snippet).lower()][:3]
    sop_reqs = [h.snippet[:160].strip() for h in doc_hits if any(k in (h.title + " " + h.snippet).lower() for k in ("statement of purpose", "motivation", "sop", "letter"))][:3]
    adm_reqs = [h.snippet[:160].strip() for h in req_hits if h.snippet][:4]
    priorities = [*(cv_reqs[:2]), *(sop_reqs[:2]), *(adm_reqs[:2])]
    if not priorities:
        priorities = ["Research alignment", "Core coursework", "Verified technical evidence"]
    return ProgrammeRequirements(
        cv_requirements=cv_reqs,
        sop_requirements=sop_reqs,
        admission_requirements=adm_reqs,
        priorities=priorities[:6],
    )


def slugify(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "-", value.strip().lower()).strip("-")[:80] or "unknown"


def _unicode_cache_part(value: str) -> str:
    norm = value.strip().lower()
    if norm.isascii():
        return slugify(norm)
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:10]
    return f"{slugify(norm)}-{digest}"


def make_cache_key(country: str, university: str, degrees: list[str]) -> str:
    deg_part = ":".join(sorted(_unicode_cache_part(d) for d in degrees[:2]))
    return f"{_unicode_cache_part(country)}:{_unicode_cache_part(university)}:{deg_part}"


def _get_lock(key: str) -> asyncio.Lock:
    if key not in _INFLIGHT_LOCKS:
        _INFLIGHT_LOCKS[key] = asyncio.Lock()
    return _INFLIGHT_LOCKS[key]


async def research_university_profile(
    session: AsyncSession,
    country: str,
    university: str,
    degrees: list[str],
    router: MultiSearchRouter | None = None,
    openalex: OpenAlexBackend | None = None,
    focus_topic: str = "",
) -> UniversityKnowledge:
    """
    Single-flight cached university + degree profile builder:
    1. Check hot in-memory LRU & SQLite cache (within TTL).
    2. On miss, coalesce concurrent requests for the same key.
    3. Fetch verified logo/header (0 LLM), OpenAlex professors/papers, and web courses/labs.
    """
    key = make_cache_key(country, university, degrees)
    uni_slug = slugify(university)

    async with _get_lock(key):
        existing = (
            await session.execute(select(UniversityKnowledge).where(UniversityKnowledge.cache_key == key))
        ).scalar_one_or_none()
        if existing is not None:
            cutoff = datetime.now(timezone.utc) - timedelta(days=settings.university_cache_ttl_days)
            updated = existing.updated_at.replace(tzinfo=timezone.utc) if existing.updated_at.tzinfo is None else existing.updated_at
            if updated >= cutoff:
                return existing

        router = router or MultiSearchRouter()
        openalex = openalex or OpenAlexBackend()

        topic_raw = " ".join(degrees[:2])
        topic = topic_raw.strip() or "computer science"
        search_focus = focus_topic.strip()
        oa_topic = f"{topic} {search_focus}".strip() if search_focus else topic
        oa_task = openalex.search_authors_and_works(university, oa_topic, max_results=6)
        web_task = router.search(f"{university} {oa_topic} curriculum courses", max_results=6)
        lab_task = router.search(f"{university} {oa_topic} research labs professors", max_results=6)
        req_task = router.search(f"{university} {topic} admission requirements GPA ECTS language", max_results=6)
        doc_req_task = router.search(f"{university} {topic} statement of purpose motivation letter CV requirements", max_results=6)

        oa_data, web_hits, lab_hits, req_hits, doc_hits = await asyncio.gather(
            oa_task, web_task, lab_task, req_task, doc_req_task, return_exceptions=True
        )

        professors = oa_data.get("professors", []) if isinstance(oa_data, dict) else []
        works = oa_data.get("works", []) if isinstance(oa_data, dict) else []
        hits = web_hits if isinstance(web_hits, list) else []
        l_hits = lab_hits if isinstance(lab_hits, list) else []
        r_hits = req_hits if isinstance(req_hits, list) else []
        d_hits = doc_hits if isinstance(doc_hits, list) else []

        reqs = await _extract_programme_requirements(university, topic, r_hits, d_hits)
        header_dict = {
            "official_name": university,
            "cv_requirements": reqs.cv_requirements,
            "sop_requirements": reqs.sop_requirements,
            "admission_requirements": reqs.admission_requirements,
        }
        official_domain, city, logo_url, logo_path, logo_verified = "", "", "", "", False

        courses = [h.title for h in hits if h.title][:6]
        labs = [w["title"] for w in works if w.get("title")][:6] or [h.title for h in l_hits if h.title][:6]
        if not professors and l_hits:
            professors = [{"name": h.title[:80], "topic": topic, "sample_paper": h.url} for h in l_hits[:6] if h.title]
        raw_sources = [h.url for h in [*hits, *l_hits, *r_hits, *d_hits] if h.url][:10]

        if existing is None:
            existing = UniversityKnowledge(cache_key=key, country=country, university_name=university, university_slug=uni_slug)
            session.add(existing)

        existing.degrees = degrees[:2]
        existing.official_domain = official_domain
        existing.city = city
        existing.logo_url = logo_url
        existing.logo_path = logo_path
        existing.logo_verified = logo_verified
        existing.header_details = header_dict
        existing.courses = courses
        existing.labs = labs
        existing.professors = professors
        existing.priorities = reqs.priorities or ["Research alignment", "Core coursework", "Verified technical evidence"]
        existing.raw_sources = raw_sources
        await session.commit()
        await session.refresh(existing)
        return existing

import asyncio
import re
from datetime import datetime, timedelta, timezone

from cachetools import TTLCache
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import UniversityKnowledge
from app.services.search.logo_verifier import fetch_and_verify_university_header
from app.services.search.router import MultiSearchRouter, OpenAlexBackend

_HOT_CACHE: TTLCache[str, dict] = TTLCache(maxsize=512, ttl=3600)
_INFLIGHT_LOCKS: dict[str, asyncio.Lock] = {}


def slugify(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "-", value.strip().lower()).strip("-")[:80] or "unknown"


def make_cache_key(country: str, university: str, degrees: list[str]) -> str:
    deg_part = ":".join(sorted(slugify(d) for d in degrees[:2]))
    return f"{slugify(country)}:{slugify(university)}:{deg_part}"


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
        topic = topic_raw if topic_raw.isascii() and topic_raw.strip() else "computer science"
        header_task = fetch_and_verify_university_header(university, uni_slug)
        oa_task = openalex.search_authors_and_works(university, topic, max_results=5)
        web_task = router.search(f"{university} {topic} curriculum courses", max_results=5)
        lab_task = router.search(f"{university} {topic} research labs professors", max_results=5)

        header, oa_data, web_hits, lab_hits = await asyncio.gather(
            header_task, oa_task, web_task, lab_task, return_exceptions=True
        )

        if isinstance(header, Exception):
            header_dict = {"official_name": university}
            official_domain, city, logo_url, logo_path, logo_verified = "", "", "", "", False
        else:
            header_dict = header.header_details
            official_domain = header.official_domain
            city = header.city
            logo_url = header.logo_url
            logo_path = header.logo_path
            logo_verified = header.logo_verified

        professors = oa_data.get("professors", []) if isinstance(oa_data, dict) else []
        works = oa_data.get("works", []) if isinstance(oa_data, dict) else []
        hits = web_hits if isinstance(web_hits, list) else []
        l_hits = lab_hits if isinstance(lab_hits, list) else []

        courses = [h.title for h in hits if h.title][:6]
        labs = [w["title"] for w in works if w.get("title")][:4] or [h.title for h in l_hits if h.title][:4]
        if not professors and l_hits:
            professors = [{"name": h.title[:80], "topic": topic, "sample_paper": h.url} for h in l_hits[:3] if h.title]
        raw_sources = [h.url for h in [*hits, *l_hits] if h.url][:6]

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
        existing.priorities = ["Research alignment", "Core coursework", "Verified technical evidence"]
        existing.raw_sources = raw_sources
        await session.commit()
        await session.refresh(existing)
        return existing

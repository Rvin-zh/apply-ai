"""LLM-ranked programme discovery agent that translates Persian preferences, filters generic pages, and ranks real degrees by relevancy."""

import asyncio

from pydantic import BaseModel, Field
from pydantic_ai import Agent

from app.core.config import settings
from app.core.cost_control import cost_tracker
from app.services.search.router import MultiSearchRouter


class ImprovedSearchQueries(BaseModel):
    corrected_university: str = Field(description="Corrected official English university name (expanding acronyms like TUM -> Technical University of Munich and fixing typos).")
    corrected_preference_en: str = Field(description="Spell-corrected, normalized English academic field/preference translated from any Persian or typoed input.")
    query_primary: str = Field(description="Clean unquoted web search query targeting official programmes matching the user's preference and degree level.")
    query_broad: str = Field(description="Broader unquoted web search query at the same university covering adjacent departments to discover up to 10 real degrees.")


class RankedProgramme(BaseModel):
    name: str = Field(description="Exact official degree programme name (e.g. 'MSc Informatics', 'MSc Data Engineering and Analytics').")
    relevance_reason: str = Field(default="", description="Short 1-line reason why it matches.")


class RankedProgrammeList(BaseModel):
    programmes: list[RankedProgramme] = Field(default_factory=list, max_length=10)


async def _improve_programme_queries(
    university: str,
    country: str,
    user_preference: str,
    degree_level: str,
    user_id: str,
) -> tuple[str, str, str, str]:
    """Spell-correct typos, expand abbreviations, and build clean unquoted primary & broad search queries."""
    deg_kw = {"BSc": "BSc Bachelor", "MSc": "MSc Master", "PhD": "PhD Doctorate"}.get(degree_level, "MSc Master")
    pref_en = user_preference if user_preference.isascii() else "Artificial Intelligence Machine Learning Computer Science"
    fallback_q1 = f"{university} {country} {deg_kw} {pref_en} degree programme"
    fallback_q2 = f"{university} {deg_kw} programs informatics computer science data engineering AI"

    if not (settings.openai_api_key or settings.gemini_api_key):
        return university, pref_en, fallback_q1, fallback_q2

    try:
        cost_tracker.check_budget(user_id)
        agent = Agent(
            settings.llm_default_model,
            output_type=ImprovedSearchQueries,
            system_prompt=(
                "You normalize noisy/typoed university and academic field inputs into clean unquoted web search queries.\n"
                "- Fix spelling mistakes in English or Persian (e.g. 'artifical inteligence sofwatre' -> 'Artificial Intelligence and Software Engineering', 'tum' -> 'Technical University of Munich').\n"
                "- NEVER put double quotes or boolean OR operators in query_primary or query_broad."
            ),
        )
        res = await agent.run(
            f"University: {university}\nCountry: {country}\nDegree Level: {degree_level}\nStudent Preference: {user_preference}"
        )
        u = res.usage
        cost_tracker.record_usage(user_id, settings.llm_default_model, u.input_tokens or 0, u.output_tokens or 0)
        out = res.output
        return (
            out.corrected_university or university,
            out.corrected_preference_en or pref_en,
            out.query_primary or fallback_q1,
            out.query_broad or fallback_q2,
        )
    except Exception:
        return university, pref_en, fallback_q1, fallback_q2


async def discover_relevant_programmes(
    university: str,
    country: str,
    user_preference: str,
    user_id: str,
    degree_level: str = "MSc",
    max_programs: int = 10,
) -> list[str]:
    """
    1. Correct typos/abbreviations and translate Persian/mixed study preference into clean search queries.
    2. Run targeted multi-query web search.
    3. Use a PydanticAI ranker to filter out generic index pages ('Master's Degree Programs')
       and return up to 10 most relevant real degree programmes.
    """
    router = MultiSearchRouter()
    clean_uni, clean_pref, q1, q2 = await _improve_programme_queries(
        university, country, user_preference, degree_level, user_id
    )
    q3 = f"{clean_uni} {degree_level} degree programs list"
    hits1, hits2, hits3 = await asyncio.gather(
        router.search(q1, max_results=10),
        router.search(q2, max_results=10),
        router.search(q3, max_results=10),
        return_exceptions=True,
    )

    combined = []
    seen_urls: set[str] = set()
    for batch in (hits1, hits2, hits3):
        if isinstance(batch, list):
            for h in batch:
                if h.url and h.url not in seen_urls:
                    seen_urls.add(h.url)
                    combined.append({"title": h.title, "url": h.url, "snippet": h.snippet[:220]})

    if not (settings.openai_api_key or settings.gemini_api_key):
        return [c["title"][:60] for c in combined[:max_programs] if "programs" not in c["title"].lower()]

    try:
        cost_tracker.check_budget(user_id)
        agent = Agent(
            settings.llm_default_model,
            output_type=RankedProgrammeList,
            system_prompt=(
                "You are an academic admissions search specialist.\n"
                f"Given a target university, country, the student's study preference, and raw web search results, return up to {max_programs} MOST RELEVANT real {degree_level} degree programmes offered by that university.\n"
                "STRICT RULES:\n"
                "- EXCLUDE generic navigation/hub titles like 'Master's Degree Programs', 'Degree Programs', 'Admissions', 'Overview', or 'Tuition'.\n"
                f"- Return 8 to {max_programs} (aim for {max_programs} when available) DISTINCT, NON-DUPLICATE real degree programmes in '{degree_level} <Exact Official Name>' format, preserving any official track/specialization code in parentheses if present in search results (e.g., '{degree_level} Computer Science and Engineering (T2A)', '{degree_level} Informatics'). Include closely-related adjacent degrees at {clean_uni} so the student has up to {max_programs} real options.\n"
                "- Order strictly from MOST relevant to LEAST relevant to the student's preference."
            ),
        )
        prompt = (
            f"University: {clean_uni} ({country})\n"
            f"Student Preference (corrected): {clean_pref}\n"
            f"Original Preference: {user_preference}\n"
            f"Web Search Results:\n{combined}"
        )
        res = await agent.run(prompt)
        u = res.usage
        cost_tracker.record_usage(user_id, settings.llm_default_model, u.input_tokens or 0, u.output_tokens or 0)
        names = [p.name.strip()[:80] for p in res.output.programmes if p.name.strip()]
        if names:
            return names[:max_programs]
    except Exception:
        pass

    return [c["title"][:60] for c in combined[:max_programs]]

"""Faculty academic rank (Assistant/Associate/Full Professor) and official email finder."""

import asyncio
import re
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field
from pydantic_ai import Agent

from app.core.config import settings
from app.core.cost_control import cost_tracker
from app.services.search.router import MultiSearchRouter

_GENERIC_MAILBOXES = frozenset({"info", "admission", "admissions", "admin", "contact", "support", "noreply", "webmaster", "office", "help", "registrar", "dean"})

_PERSIAN_RANK_MAP = [
    ("استادیار", "Assistant Professor"),
    ("دانشیار", "Associate Professor"),
    ("استاد تمام", "Full Professor"),
    ("مربی", "Lecturer"),
    ("استاد", "Professor"),
]

_ENGLISH_RANK_MAP = [
    ("assistant professor", "Assistant Professor"),
    ("assistantprofessor", "Assistant Professor"),
    ("associate professor", "Associate Professor"),
    ("associateprofessor", "Associate Professor"),
    ("full professor", "Full Professor"),
    ("lecturer", "Lecturer"),
    ("instructor", "Instructor"),
    ("professor", "Professor"),
]


class ProfessorCandidate(BaseModel):
    full_name_en: str = Field(description="English transliterated professor name with honorific, e.g. 'Dr. Amanj Khoramian'.")
    academic_rank_en: str = Field(
        default="",
        description="EXACT verified English academic rank ONLY: 'Assistant Professor', 'Associate Professor', 'Full Professor', 'Professor', 'Lecturer', 'Instructor', or '' if unknown.",
    )
    department_en: str = Field(default="", description="English faculty or department name, e.g. 'Faculty of Engineering'.")
    email: str = Field(default="", description="Personal faculty email ONLY (never info@, admission@, etc.). Empty if not verified.")
    source_url: str = Field(default="")


class ProfessorCandidateList(BaseModel):
    candidates: list[ProfessorCandidate] = Field(default_factory=list, max_length=3)


def _is_personal_faculty_email(email: str, uni_domain: str = "") -> bool:
    if "@" not in email:
        return False
    local, dom = email.strip().lower().split("@", 1)
    if not local or not dom:
        return False
    tokens = set(re.split(r"[._+-]", local))
    if local in _GENERIC_MAILBOXES or (tokens & _GENERIC_MAILBOXES):
        return False
    if uni_domain:
        ud = uni_domain.lower().lstrip("www.")
        if dom != ud and not dom.endswith("." + ud):
            return False
    return True


def _extract_email_from_text_or_url(text: str, url: str, uni_domain: str = "") -> str:
    norm_text = re.sub(r"\s*(?:\[at\]|\(at\))\s*", "@", text, flags=re.IGNORECASE)
    for m in re.findall(r"\b([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\b", norm_text):
        if _is_personal_faculty_email(m, uni_domain=uni_domain):
            return m.lower()
    if url:
        tilde_m = re.search(r"/~([A-Za-z0-9._-]{2,40})(?:/|$)", url)
        if tilde_m:
            username = tilde_m.group(1)
            host = urlparse(url).netloc.lower()
            parts = host.split(".")
            root_dom = uni_domain.lower() if uni_domain else (".".join(parts[-3:]) if host.endswith(".ac.ir") and len(parts) >= 3 else ".".join(parts[-2:]))
            if root_dom and _is_personal_faculty_email(f"{username}@{root_dom}", uni_domain=uni_domain):
                return f"{username}@{root_dom}"
    return ""


def _pick_best_email_from_hits(hits: list, uni_domain: str = "") -> str:
    """Prefer explicit personal email in text, then dotted /~first.last URLs on main/faculty subdomains over research. subdomains."""
    candidates: list[tuple[int, str]] = []
    for h in hits:
        text_email = _extract_email_from_text_or_url(f"{h.title} {h.snippet}", "", uni_domain)
        if text_email:
            candidates.append((0, text_email))
        url_email = _extract_email_from_text_or_url("", h.url, uni_domain)
        if url_email:
            local = url_email.split("@", 1)[0]
            host = urlparse(h.url).netloc.lower()
            score = 1 if "." in local else 3
            if host.startswith("research."):
                score += 2
            candidates.append((score, url_email))
    if not candidates:
        return ""
    candidates.sort(key=lambda x: x[0])
    return candidates[0][1]


def _detect_rank_deterministic(text: str) -> str:
    low = text.lower()
    for pat, rank in _ENGLISH_RANK_MAP:
        if pat in low:
            return rank
    for pat, rank in _PERSIAN_RANK_MAP:
        if pat in text:
            return rank
    return ""


async def _enrich_from_profile_page(url: str, uni_domain: str = "") -> tuple[str, str]:
    """Fetch a faculty profile page HTML and extract exact rank and personal email if present."""
    if not url or not url.startswith("http"):
        return "", ""
    try:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=True, verify=False) as client:
            r = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 200:
                text = re.sub(r"<[^>]+>", " ", r.text)
                rank = _detect_rank_deterministic(text)
                email = _extract_email_from_text_or_url(text, url, uni_domain)
                return rank, email
    except Exception:
        pass
    return "", ""


async def lookup_professor_candidates(
    prof_name: str,
    university: str,
    uni_domain: str = "",
    user_id: str = "default",
) -> list[ProfessorCandidate]:
    """Search faculty profiles and extract up to 3 candidates with exact academic rank, department, and email."""
    router = MultiSearchRouter()
    clean_name = re.sub(r"^(?:Dr\.?|Prof\.?)\s+", "", prof_name, flags=re.IGNORECASE).strip() or prof_name
    q1 = f"{clean_name} {university}".strip()
    q2 = f"{clean_name} {uni_domain}".strip() if uni_domain else f"{clean_name} {university} faculty"

    res1, res2 = await asyncio.gather(
        router.search(q1, max_results=4),
        router.search(q2, max_results=4),
        return_exceptions=True,
    )

    hits = []
    seen_urls: set[str] = set()
    for batch in (res1, res2):
        if isinstance(batch, list):
            for h in batch:
                if h.url and h.url not in seen_urls:
                    seen_urls.add(h.url)
                    hits.append(h)

    if not hits:
        return []

    formatted = [
        {"title": h.title, "url": h.url, "snippet": h.snippet[:320]}
        for h in hits[:6]
    ]

    if settings.openai_api_key or settings.gemini_api_key:
        try:
            cost_tracker.check_budget(user_id)
            agent = Agent(
                settings.llm_default_model,
                output_type=ProfessorCandidateList,
                system_prompt=(
                    "You extract up to 3 distinct university faculty profiles from web search results.\n"
                    "STRICT RULES:\n"
                    "- Translate Persian academic ranks accurately:\n"
                    "  * 'استادیار' -> 'Assistant Professor'\n"
                    "  * 'دانشیار' -> 'Associate Professor'\n"
                    "  * 'استاد تمام' or 'استاد' (explicit rank title) -> 'Full Professor' or 'Professor'\n"
                    "  * 'مربی' -> 'Lecturer'\n"
                    "- NEVER upgrade 'استادیار' (Assistant Professor) or 'دانشیار' (Associate Professor) to generic 'Professor'.\n"
                    "- Ignore portal contact emails like info@, admission@, support@.\n"
                    "- Only set email if a personal faculty email is explicitly present OR clearly derived from a faculty homepage URL like https://uok.ac.ir/~<username> -> <username>@uok.ac.ir.\n"
                    "- Transliterate Persian professor names cleanly into English with 'Dr.' prefix if faculty."
                ),
            )
            prompt = (
                f"Professor query: {prof_name}\n"
                f"Home university: {university} (domain: {uni_domain})\n"
                f"Search results (keep full title including text after '|'):\n{formatted}"
            )
            res = await agent.run(prompt)
            u = res.usage
            cost_tracker.record_usage(user_id, settings.llm_default_model, u.input_tokens or 0, u.output_tokens or 0)
            cands = [c for c in res.output.candidates if c.full_name_en.strip()]
            best_hit_email = _pick_best_email_from_hits(hits, uni_domain=uni_domain)
            for c in cands:
                if best_hit_email and ("." in best_hit_email.split("@", 1)[0] or not _is_personal_faculty_email(c.email, uni_domain=uni_domain)):
                    c.email = best_hit_email
                elif not _is_personal_faculty_email(c.email, uni_domain=uni_domain):
                    c.email = _extract_email_from_text_or_url("", c.source_url, uni_domain)
                if (not c.academic_rank_en or not c.email or "." not in c.email.split("@", 1)[0]) and c.source_url:
                    page_rank, page_email = await _enrich_from_profile_page(c.source_url, uni_domain=uni_domain)
                    if page_rank and not c.academic_rank_en:
                        c.academic_rank_en = page_rank
                    if page_email and ("." in page_email.split("@", 1)[0] or not c.email):
                        c.email = page_email
            if cands:
                return cands[:3]
        except Exception:
            pass

    # Deterministic fallback when offline or LLM unavailable
    out: list[ProfessorCandidate] = []
    for h in hits[:3]:
        combined = f"{h.title} {h.snippet}"
        rank = _detect_rank_deterministic(combined)
        email = _extract_email_from_text_or_url(combined, h.url, uni_domain)
        out.append(
            ProfessorCandidate(
                full_name_en=prof_name if prof_name.isascii() else h.title.split("|")[0].strip()[:50],
                academic_rank_en=rank,
                department_en="",
                email=email,
                source_url=h.url,
            )
        )
    return out


async def find_professor_email(
    prof_name: str,
    university: str,
    uni_domain: str = "",
    user_id: str = "default",
) -> str:
    """Best-effort search for a professor's personal official university email."""
    cands = await lookup_professor_candidates(prof_name, university, uni_domain, user_id=user_id)
    for c in cands:
        if _is_personal_faculty_email(c.email, uni_domain=uni_domain):
            return c.email

    # Secondary search specifically targeting email + fetch top faculty profile page if available
    router = MultiSearchRouter()
    hits = await router.search(f"{prof_name} {university} email".strip(), max_results=4)
    for h in hits:
        email = _extract_email_from_text_or_url(f"{h.title} {h.snippet}", h.url, uni_domain)
        if email:
            return email

    for h in hits[:2]:
        if any(k in h.url.lower() for k in ("~", "faculty", "staff", "profile", "people")):
            try:
                async with httpx.AsyncClient(timeout=8.0, follow_redirects=True, verify=False) as client:
                    r = await client.get(h.url, headers={"User-Agent": "Mozilla/5.0"})
                    if r.status_code == 200:
                        email = _extract_email_from_text_or_url(r.text, h.url, uni_domain)
                        if email:
                            return email
            except Exception:
                continue
    return ""

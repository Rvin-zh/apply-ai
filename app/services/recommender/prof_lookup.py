"""Faculty academic rank and official personal email lookup & LLM validation.

Step-by-step pipeline in this module:
1. Search (`lookup_professor_candidates`):
   - Strips honorifics ('Dr.', 'Prof.') and runs two parallel unquoted web searches
     using the professor's name, university name, and official university domain.
   - Optionally fetches the top faculty profile page HTML when rank or email is missing.
   - Uses a PydanticAI structured extractor to transliterate the professor's name,
     identify their exact academic rank (e.g., 'Assistant Professor', 'Associate Professor'),
     department, and candidate personal email.
2. Email Extraction & Validation (`_extract_email_from_text_or_url`, `validate_professor_email`):
   - Extracts explicit or `[at]`-obfuscated emails and `/~username` profile URLs,
     filtering out generic university mailboxes (`info@`, `admissions@`, etc.) and
     enforcing the home university's domain when known.
   - Uses the LLM (`validate_professor_email`) to confirm that a candidate email
     actually belongs to the target professor at that university.
   - Professor emails are never cached; each lookup is performed fresh.
"""

import asyncio
import re
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field
from pydantic_ai import Agent

from app.core.config import settings
from app.core.cost_control import cost_tracker
from app.services.search.router import MultiSearchRouter

_GENERIC_MAILBOXES = frozenset(
    {"info", "admission", "admissions", "admin", "contact", "support", "noreply", "webmaster", "office", "help", "registrar", "dean"}
)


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


class EmailValidationResult(BaseModel):
    is_valid: bool = Field(description="True only if the email is a personal faculty email belonging to this professor at this university.")
    reason: str = Field(default="", description="Short 1-line explanation.")


def _is_personal_faculty_email(email: str, uni_domain: str = "") -> bool:
    """Check deterministically that an email is non-generic and matches the university domain.

    Steps:
    1. Verify basic `local@domain` structure.
    2. Reject generic/shared university mailboxes (e.g., `info@`, `admissions.som@`).
    3. If `uni_domain` is provided, ensure the email domain matches it or its subdomain.

    Example:
        >>> _is_personal_faculty_email("s.sulaimany@uok.ac.ir", "uok.ac.ir")
        True
        >>> _is_personal_faculty_email("admissions.som@ukh.edu.krd", "uok.ac.ir")
        False
    """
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
    """Extract a personal faculty email from snippet/HTML text or a `/~username` profile URL.

    Steps:
    1. Normalize `[at]` / `(at)` obfuscations in `text` and scan for email addresses
       that pass `_is_personal_faculty_email`.
    2. If none found in `text`, inspect `url` for `/~<username>` and pair it with
       `uni_domain` (or the root academic domain).

    Example:
        >>> _extract_email_from_text_or_url("Email: S.Sulaimany [at] Uok.ac.ir", "", "uok.ac.ir")
        's.sulaimany@uok.ac.ir'
    """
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
    """Rank candidate emails across search hits, preferring explicit text emails and dotted usernames.

    Steps:
    1. Score explicit emails found in hit titles/snippets highest (priority 0).
    2. Score `/~first.last` URLs (priority 1) above non-dotted usernames (priority 3),
       penalizing `research.` subdomains (+2) where dots are often omitted.
    3. Return the highest-priority email, or `""` if none found.

    Example:
        Given hits containing `research.uok.ac.ir/~ssulaimany` and `S.Sulaimany [at] Uok.ac.ir`,
        returns `'s.sulaimany@uok.ac.ir'`.
    """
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


async def _fetch_profile_text(url: str) -> str:
    """Fetch a faculty profile page and return plain stripped text for LLM/email inspection.

    Steps:
    1. Validate that `url` is an HTTP(S) URL.
    2. Fetch the page with an 8s timeout (`verify=False` for university portals).
    3. Strip HTML tags and return up to 3,000 characters of clean text.
    """
    if not url or not url.startswith("http"):
        return ""
    try:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=True, verify=False) as client:
            r = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 200:
                return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r.text)).strip()[:3000]
    except Exception:
        pass
    return ""


async def validate_professor_email(
    email: str,
    prof_name: str,
    university: str,
    uni_domain: str = "",
    context_text: str = "",
    user_id: str = "default",
) -> bool:
    """Validate whether a candidate email genuinely belongs to the target professor.

    Steps:
    1. Run `_is_personal_faculty_email` to reject generic mailboxes and wrong domains.
    2. If an LLM API key is configured, ask the LLM (`EmailValidationResult`) to verify
       that the email matches `prof_name` at `university` given `context_text`.

    Example:
        >>> await validate_professor_email("s.sulaimany@uok.ac.ir", "Sadegh Sulaimany", "University of Kurdistan", "uok.ac.ir")
        True
    """
    if not _is_personal_faculty_email(email, uni_domain=uni_domain):
        return False
    if not (settings.openai_api_key or settings.gemini_api_key):
        return True
    try:
        cost_tracker.check_budget(user_id)
        agent = Agent(
            settings.llm_default_model,
            output_type=EmailValidationResult,
            system_prompt=(
                "You verify whether a candidate email address genuinely belongs to the named university professor.\n"
                "Reject generic university/admissions/department emails, student emails, or emails belonging to a different person."
            ),
        )
        res = await agent.run(
            f"Professor: {prof_name}\nUniversity: {university} (domain: {uni_domain})\n"
            f"Candidate Email: {email}\nSupporting Context:\n{context_text[:1200]}"
        )
        u = res.usage
        cost_tracker.record_usage(user_id, settings.llm_default_model, u.input_tokens or 0, u.output_tokens or 0)
        return bool(res.output.is_valid)
    except Exception:
        return False


async def lookup_professor_candidates(
    prof_name: str,
    university: str,
    uni_domain: str = "",
    user_id: str = "default",
) -> list[ProfessorCandidate]:
    """Search faculty profiles and extract up to 3 candidates with exact rank, department, and validated email.

    Steps:
    1. Strip `Dr.`/`Prof.` prefixes and run two parallel web searches (`name + university` and `name + domain`).
    2. Deduplicate hits and, if an LLM key is configured, extract `ProfessorCandidateList`
       (transliterating names and translating exact Persian academic ranks).
    3. Pick the best candidate email from hits/profile HTML and validate it with `validate_professor_email`.

    Example:
        >>> cands = await lookup_professor_candidates("صادق سلیمانی", "University of Kurdistan", "uok.ac.ir")
        >>> cands[0].academic_rank_en, cands[0].email
        ('Associate Professor', 's.sulaimany@uok.ac.ir')
    """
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

    formatted = [{"title": h.title, "url": h.url, "snippet": h.snippet[:320]} for h in hits[:6]]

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
            for c in cands:
                name_tokens = [
                    t.lower()
                    for t in re.findall(r"[A-Za-z]{3,}", c.full_name_en)
                    if t.lower() not in {"dr", "prof", "professor"}
                ]
                cand_hits = [
                    h
                    for h in hits
                    if (c.source_url and h.url == c.source_url)
                    or (name_tokens and any(tok in f"{h.title} {h.snippet} {h.url}".lower() for tok in name_tokens))
                ]
                cand_ctx = "\n".join(f"{h.title} | {h.snippet}" for h in cand_hits[:4]) or c.source_url
                cand_hit_email = _pick_best_email_from_hits(cand_hits, uni_domain=uni_domain) if cand_hits else ""
                if cand_hit_email and ("." in cand_hit_email.split("@", 1)[0] or not _is_personal_faculty_email(c.email, uni_domain=uni_domain)):
                    c.email = cand_hit_email
                elif not _is_personal_faculty_email(c.email, uni_domain=uni_domain):
                    c.email = _extract_email_from_text_or_url("", c.source_url, uni_domain)
                if (not c.email or "." not in c.email.split("@", 1)[0]) and c.source_url:
                    page_text = await _fetch_profile_text(c.source_url)
                    page_email = _extract_email_from_text_or_url(page_text, c.source_url, uni_domain)
                    if page_email and ("." in page_email.split("@", 1)[0] or not c.email):
                        c.email = page_email
                if c.email and not await validate_professor_email(
                    c.email, c.full_name_en, university, uni_domain=uni_domain, context_text=cand_ctx, user_id=user_id
                ):
                    c.email = ""
            if cands:
                return cands[:3]
        except Exception:
            pass

    # Offline / no-LLM fallback
    out: list[ProfessorCandidate] = []
    for h in hits[:3]:
        email = _extract_email_from_text_or_url(f"{h.title} {h.snippet}", h.url, uni_domain)
        out.append(
            ProfessorCandidate(
                full_name_en=prof_name if prof_name.isascii() else h.title.split("|")[0].strip()[:50],
                academic_rank_en="",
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
    """Find and LLM-validate a professor's personal official university email (no caching).

    Steps:
    1. Run `lookup_professor_candidates` and return the first validated email if present.
    2. Otherwise run a targeted `<name> <university> email` search, extract candidate emails
       from snippets or profile pages, and validate with `validate_professor_email`.

    Example:
        >>> await find_professor_email("Sadegh Sulaimany", "University of Kurdistan", "uok.ac.ir")
        's.sulaimany@uok.ac.ir'
    """
    cands = await lookup_professor_candidates(prof_name, university, uni_domain, user_id=user_id)
    for c in cands:
        if c.email:
            return c.email

    router = MultiSearchRouter()
    clean_name = re.sub(r"^(?:Dr\.?|Prof\.?)\s+", "", prof_name, flags=re.IGNORECASE).strip() or prof_name
    hits = await router.search(f"{clean_name} {university} email".strip(), max_results=4)
    snippet_ctx = "\n".join(f"{h.title} | {h.snippet}" for h in hits)
    for h in hits:
        email = _extract_email_from_text_or_url(f"{h.title} {h.snippet}", h.url, uni_domain)
        if email and await validate_professor_email(email, prof_name, university, uni_domain, snippet_ctx, user_id):
            return email

    for h in hits[:2]:
        if any(k in h.url.lower() for k in ("~", "faculty", "staff", "profile", "people")):
            page_text = await _fetch_profile_text(h.url)
            email = _extract_email_from_text_or_url(page_text, h.url, uni_domain)
            if email and await validate_professor_email(email, prof_name, university, uni_domain, page_text, user_id):
                return email
    return ""

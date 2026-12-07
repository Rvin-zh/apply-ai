import io
import re
from pathlib import Path

import docx
import pymupdf

from app.schemas.facts import (
    EducationEntry,
    IdentityInfo,
    ProjectEntry,
    TAExperience,
    VerifiedFactBank,
    VolunteerEntry,
    WorkOrResearchEntry,
)

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"(?:\+?\d[\d\s\-()]{7,16}\d)")
_GITHUB_RE = re.compile(r"(?:https?://)?(?:www\.)?github\.com/[A-Za-z0-9_.-]+", re.IGNORECASE)
_LINKEDIN_RE = re.compile(r"(?:https?://)?(?:www\.)?linkedin\.com/in/[A-Za-z0-9_.-]+", re.IGNORECASE)
_SCHOLAR_RE = re.compile(r"(?:https?://)?scholar\.google\.com/[^\s,)>]+", re.IGNORECASE)
_GPA_RE = re.compile(r"(?:gpa|معدل)\s*[:\-]?\s*(\d{1,2}(?:\.\d{1,2})?)\s*/\s*(\d{1,2}(?:\.\d+)?)", re.IGNORECASE)
_TA_RE = re.compile(r"\b(?:teaching assistant|ta|دستیار آموزشی|حل‌تمرین)\b", re.IGNORECASE)
_VOLUNTEER_RE = re.compile(r"\b(?:volunteer|mentoring|acm|ieee|داوطلبانه|انجمن علمی)\b", re.IGNORECASE)
_BULLET_PREFIX_RE = re.compile(r"^[•·▪▸►\-*]+\s*")


def _clean_line(line: str) -> str:
    return _BULLET_PREFIX_RE.sub("", line.strip()).strip()


def extract_text_from_file(file_bytes: bytes, filename: str) -> str:
    """Deterministically extract plain text from PDF, DOCX, or TXT at $0 LLM cost."""
    ext = Path(filename).suffix.lower()
    if ext == ".pdf":
        doc = pymupdf.open(stream=file_bytes, filetype="pdf")
        return "\n".join(page.get_text("text") for page in doc)
    if ext in {".docx", ".doc"}:
        d = docx.Document(io.BytesIO(file_bytes))
        return "\n".join(p.text for p in d.paragraphs if p.text.strip())
    return file_bytes.decode("utf-8", errors="ignore")


def parse_cv_deterministic(file_bytes: bytes, filename: str) -> tuple[VerifiedFactBank, list[str]]:
    """Parse CV into VerifiedFactBank without an LLM, merging wrapped lines and extracting contact details."""
    text = extract_text_from_file(file_bytes, filename)
    raw_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]

    email_m = _EMAIL_RE.search(text)
    phone_m = _PHONE_RE.search(" ".join(raw_lines[:6]))
    gh_m = _GITHUB_RE.search(text)
    li_m = _LINKEDIN_RE.search(text)
    sc_m = _SCHOLAR_RE.search(text)

    def _norm_url(m: re.Match | None) -> str:
        if not m:
            return ""
        u = m.group(0)
        return u if u.startswith("http") else f"https://{u}"

    _HEADER_NOISE = {
        "academic cv",
        "curriculum vitae",
        "cv",
        "resume",
        "résumé",
        "personal information",
        "profile",
        "contact",
        "رزومه",
    }
    picked_name = ""
    for ln in raw_lines[:6]:
        cand = _clean_line(ln)
        low = cand.lower().strip(":- ")
        if not cand or low in _HEADER_NOISE:
            continue
        if "@" in cand or "http" in low or "github.com" in low or "linkedin.com" in low:
            continue
        if re.fullmatch(r"[\d\s+\-()]+", cand):
            continue
        picked_name = cand[:80]
        break

    identity = IdentityInfo(
        full_name=picked_name,
        email=email_m.group(0) if email_m else "",
        phone=phone_m.group(0).strip() if phone_m else "",
        github=_norm_url(gh_m),
        linkedin=_norm_url(li_m),
        scholar=_norm_url(sc_m),
    )

    gpa_m = _GPA_RE.search(text)
    course_m = re.search(r"Selected coursework included\s+([^\n]+(?:\n[^\n]+)?)", text, re.IGNORECASE)
    sup_m = re.search(r"Supervised by\s+([^\n]+)", text, re.IGNORECASE)
    education: list[EducationEntry] = []
    if gpa_m or any("university" in ln.lower() or "دانشگاه" in ln for ln in raw_lines):
        uni_line = next((_clean_line(ln) for ln in raw_lines if "university" in ln.lower() or "دانشگاه" in ln), "")
        courses_list = [c.strip().rstrip(".") for c in course_m.group(1).replace(" and ", ", ").split(",") if c.strip()] if course_m else []
        education.append(
            EducationEntry(
                university=uni_line[:120],
                gpa=gpa_m.group(1) if gpa_m else "",
                scale=gpa_m.group(2) if gpa_m else "20",
                supervisor=sup_m.group(1).strip() if sup_m else "",
                relevant_courses=courses_list[:10],
            )
        )

    has_ta = bool(_TA_RE.search(text))
    ta_entries = [{"course": _clean_line(ln), "term": "", "professor": "", "duties": ""} for ln in raw_lines if _TA_RE.search(ln)][:3]

    has_vol = bool(_VOLUNTEER_RE.search(text))
    vol_entries = [{"org": _clean_line(ln), "role": "", "dates": "", "summary": ""} for ln in raw_lines if _VOLUNTEER_RE.search(ln)][:3]

    _SECTION_RULES = (
        ("skills", ("skill", "مهارت", "technologies", "tools")),
        ("languages", ("language", "زبان")),
        ("projects", ("project", "پروژه")),
        ("work", ("experience", "employment", "سابقه", "career")),
        ("education", ("education", "academic", "تحصیلات")),
        ("awards", ("competition", "award", "honor", "certificate")),
    )

    skills: list[str] = []
    projects: list[ProjectEntry] = []
    work: list[WorkOrResearchEntry] = []
    awards: list[str] = []
    languages: list[str] = []
    section = ""
    for ln in raw_lines[1:]:
        is_bullet = bool(_BULLET_PREFIX_RE.match(ln))
        cleaned = _clean_line(ln)
        if not cleaned:
            continue
        low = cleaned.lower()

        matched_heading = ""
        inline_tail = ""
        if not is_bullet:
            if ":" in cleaned or "：" in cleaned:
                head, tail = re.split(r"[:：]", cleaned, maxsplit=1)
                head_low = head.strip().lower()
                if len(head.strip()) <= 35:
                    for sec_name, kws in _SECTION_RULES:
                        if any(k in head_low for k in kws):
                            matched_heading = sec_name
                            inline_tail = tail.strip()
                            break
            if not matched_heading and len(cleaned) <= 45:
                for sec_name, kws in _SECTION_RULES:
                    if any(k in low for k in kws):
                        matched_heading = sec_name
                        break

        if matched_heading:
            section = matched_heading
            if not inline_tail:
                continue
            cleaned = inline_tail
            low = cleaned.lower()

        lang_added = False
        if "toefl" in low or "ielts" in low or "cefr" in low:
            languages.append(cleaned)
            lang_added = True

        if section == "skills":
            parts = [p.strip() for p in re.split(r"[,|•·;]", cleaned) if p.strip()]
            skills.extend(parts)
        elif section == "languages" and not lang_added:
            parts = [p.strip() for p in re.split(r"[,|•·;]", cleaned) if p.strip()]
            languages.extend(parts)
        elif section == "projects":
            if is_bullet and projects:
                prev_out = projects[-1].verified_outcome
                projects[-1].verified_outcome = f"{prev_out}; {cleaned}" if prev_out else cleaned[:240]
            elif not is_bullet and projects and cleaned[0].islower():
                projects[-1].title = f"{projects[-1].title} {cleaned}"[:220]
            elif len(projects) < 8 and len(cleaned) > 4:
                projects.append(ProjectEntry(title=cleaned[:220]))
        elif section == "work":
            if is_bullet and work:
                if len(work[-1].bullets) < 8:
                    work[-1].bullets.append(cleaned[:240])
            elif not is_bullet and work and cleaned[0].islower():
                work[-1].role = f"{work[-1].role} {cleaned}"[:220]
            elif len(work) < 8 and len(cleaned) > 4:
                work.append(WorkOrResearchEntry(role=cleaned[:220]))
        elif section == "awards" and len(awards) < 8 and len(cleaned) > 4:
            awards.append(cleaned[:180])
        elif section == "education" and not education and len(cleaned) > 4:
            education.append(EducationEntry(university=cleaned[:120], gpa=gpa_m.group(1) if gpa_m else "", scale=gpa_m.group(2) if gpa_m else "20"))

    bank = VerifiedFactBank(
        identity=identity,
        education=education,
        ta_experience=TAExperience(has_ta=has_ta, entries=ta_entries),
        work_experience=work,
        projects=projects,
        volunteer_work=VolunteerEntry(has_volunteer=has_vol, entries=vol_entries),
        awards=awards,
        skills=list(dict.fromkeys(skills))[:30],
        languages=languages,
        raw_cv_text=text[:8000],
    )

    gaps: list[str] = []
    if not education or not education[0].gpa:
        gaps.append("gpa_and_rank")
    if not identity.github or not identity.linkedin:
        gaps.append("public_links")
    if not has_ta:
        gaps.append("ask_ta")
    if not has_vol:
        gaps.append("ask_volunteer")
    if not projects:
        gaps.append("projects")
    gaps.append("cv_layout")
    return bank, gaps

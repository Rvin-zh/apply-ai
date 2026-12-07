from typing import Literal, Optional

from pydantic import BaseModel, Field


class IdentityInfo(BaseModel):
    full_name: str = ""
    city_country: str = ""
    email: str = ""
    phone: str = ""
    github: str = ""
    linkedin: str = ""
    scholar: str = ""
    website: str = ""


class EducationEntry(BaseModel):
    degree: str = ""
    major: str = ""
    university: str = ""
    location: str = ""
    start_date: str = ""
    end_date: str = ""
    gpa: str = ""
    scale: str = "20"
    rank_or_avg: str = ""
    thesis_title: str = ""
    supervisor: str = ""
    thesis_summary: str = ""
    relevant_courses: list[str] = Field(default_factory=list)
    transferred_credits_note: str = ""


class TAExperience(BaseModel):
    has_ta: Optional[bool] = None
    entries: list[dict[str, str]] = Field(default_factory=list)  # course, term, professor, duties


class WorkOrResearchEntry(BaseModel):
    role: str = ""
    organization: str = ""
    entry_type: str = ""  # RA | Internship | Full-time | Part-time | Freelance
    start_date: str = ""
    end_date: str = ""
    bullets: list[str] = Field(default_factory=list)


class ProjectEntry(BaseModel):
    title: str = ""
    stack: list[str] = Field(default_factory=list)
    role_scope: str = ""
    verified_outcome: str = ""
    url: str = ""


class VolunteerEntry(BaseModel):
    has_volunteer: Optional[bool] = None
    entries: list[dict[str, str]] = Field(default_factory=list)  # org, role, dates, summary


class SOPInputs(BaseModel):
    core_question: str = ""
    strongest_proof_titles: list[str] = Field(default_factory=list)
    selected_courses_labs: list[str] = Field(default_factory=list)
    target_professors: list[dict[str, str]] = Field(default_factory=list)  # name, topic, question, read_paper
    post_grad_goal: str = ""


class RecommendationInputs(BaseModel):
    professor_name: str = ""
    professor_title: str = ""
    professor_email: str = ""
    department: str = ""
    years_known: str = ""
    courses_taught: list[str] = Field(default_factory=list)
    grades_achieved: str = ""
    research_or_ta_activities: str = ""


class VerifiedFactBank(BaseModel):
    """Canonical sliced source-of-truth for a user's academic & career facts."""

    identity: IdentityInfo = Field(default_factory=IdentityInfo)
    education: list[EducationEntry] = Field(default_factory=list)
    ta_experience: TAExperience = Field(default_factory=TAExperience)
    research_experience: list[WorkOrResearchEntry] = Field(default_factory=list)
    work_experience: list[WorkOrResearchEntry] = Field(default_factory=list)
    projects: list[ProjectEntry] = Field(default_factory=list)
    publications: list[str] = Field(default_factory=list)
    volunteer_work: VolunteerEntry = Field(default_factory=VolunteerEntry)
    awards: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    languages: list[str] = Field(default_factory=list)
    sop_inputs: SOPInputs = Field(default_factory=SOPInputs)
    rec_inputs: RecommendationInputs = Field(default_factory=RecommendationInputs)
    sop_themes_summary: str = ""
    raw_cv_text: str = ""
    improvement_qa: list[dict[str, str]] = Field(default_factory=list)
    cv_layout: Literal["eu_a4_1page", "eu_a4_2page", "us_letter_1page", "rendercv_harvard"] = "eu_a4_1page"

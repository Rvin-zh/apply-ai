import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import UserMemory
from app.schemas.facts import VerifiedFactBank

MAX_TURN_SUMMARIES = 3
MAX_USER_RULES = 10


async def get_or_create_memory(session: AsyncSession, user_id: str) -> UserMemory:
    """Fetch or initialize a user's two-tier memory record."""
    mem = (await session.execute(select(UserMemory).where(UserMemory.user_id == user_id))).scalar_one_or_none()
    if mem is None:
        mem = UserMemory(user_id=user_id, fact_bank=VerifiedFactBank().model_dump())
        session.add(mem)
        await session.flush()
    return mem


def update_working_state(
    mem: UserMemory,
    step: str,
    turn_summary: str = "",
    pending_fields: list[str] | None = None,
) -> None:
    """Update short-term working state with a bounded 3-turn sliding window."""
    mem.current_step = step
    if pending_fields is not None:
        mem.pending_fields = list(pending_fields)
    if turn_summary:
        summaries = list(mem.turn_summaries or [])
        summaries.append(turn_summary[:180].strip())
        mem.turn_summaries = summaries[-MAX_TURN_SUMMARIES:]


def upsert_fact_slice(mem: UserMemory, slice_name: str, data: Any) -> VerifiedFactBank:
    """Upsert a single slice of VerifiedFactBank in place without appending duplicate history."""
    bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
    if not hasattr(bank, slice_name):
        raise ValueError(f"Unknown fact_bank slice: {slice_name}")
    setattr(bank, slice_name, data)
    mem.fact_bank = bank.model_dump()
    return bank


def add_user_rule(mem: UserMemory, rule: str) -> list[str]:
    """Store a compact preference or correction rule (deduplicated, max 10, <=15 words)."""
    cleaned = " ".join(rule.strip().split()[:15])
    if not cleaned:
        return list(mem.user_rules or [])
    rules = [r for r in (mem.user_rules or []) if r.lower() != cleaned.lower()]
    rules.append(cleaned)
    mem.user_rules = rules[-MAX_USER_RULES:]
    return mem.user_rules


def build_prompt_context(mem: UserMemory, slices: list[str]) -> str:
    """Build an ultra-lean prompt context (~80-token header + only requested fact slices)."""
    bank = VerifiedFactBank.model_validate(mem.fact_bank or {})
    gpa = bank.education[0].gpa if bank.education else "N/A"
    deg = bank.education[0].degree if bank.education else "N/A"

    header = {
        "lang": mem.lang,
        "target_country": mem.target_country,
        "target_uni": mem.target_university,
        "target_degrees": mem.target_degrees,
        "degree": deg,
        "gpa": gpa,
        "cv_layout": bank.cv_layout,
        "rules": mem.user_rules or [],
        "recent_turns": mem.turn_summaries or [],
    }

    valid_slices = {s for s in slices if hasattr(bank, s)}
    selected_facts = bank.model_dump(include=valid_slices)

    return (
        "USER_HEADER:\n"
        + json.dumps(header, ensure_ascii=False)
        + "\nFACT_SLICES:\n"
        + json.dumps(selected_facts, ensure_ascii=False)
    )

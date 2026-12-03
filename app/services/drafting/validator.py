"""Ultra-fast answer validator: deterministic $0 checks first, tiny LLM fallback only when ambiguous."""

import re

from pydantic import BaseModel
from pydantic_ai import Agent

from app.core.config import settings

_NEGATIVE_PATTERNS = re.compile(
    r"^(?:no|nope|nah|none|n/a|nothing|skip|pass|خیر|نه|ندارم|نیست|رد شدن|هیچ|نداشتم)\.?$",
    re.IGNORECASE,
)


class AnswerValidation(BaseModel):
    is_valid: bool
    is_negative_skip: bool = False
    cleaned_value: str = ""
    feedback: str = ""


async def validate_step_answer(step: str, text: str, lang: str = "en") -> AnswerValidation:
    """Validate user input before advancing to the next bot step."""
    cleaned = text.strip()
    if not cleaned:
        msg = "لطفاً پاسخ خود را وارد کنید." if lang == "fa" else "Please enter a valid answer."
        return AnswerValidation(is_valid=False, feedback=msg)

    if _NEGATIVE_PATTERNS.match(cleaned):
        return AnswerValidation(is_valid=True, is_negative_skip=True, cleaned_value="")

    if step == "awaiting_rec_years":
        norm = cleaned.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
        if norm.isdigit():
            return AnswerValidation(is_valid=True, is_negative_skip=False, cleaned_value=f"{norm} years")
        return AnswerValidation(is_valid=True, is_negative_skip=False, cleaned_value=norm)

    if len(cleaned) < 2:
        msg = "پاسخ خیلی کوتاه است؛ لطفاً واضح‌تر بنویسید." if lang == "fa" else "Your answer is too short; please provide a bit more detail."
        return AnswerValidation(is_valid=False, feedback=msg)

    # Use tiny fast model only for open-ended detail steps when OpenAI/Gemini key is configured
    if step in {"awaiting_ta_details", "awaiting_vol_details"} and len(cleaned.split()) < 3:
        try:
            model = settings.openai_model if settings.openai_api_key else settings.llm_fast_model
            agent = Agent(
                model,
                output_type=AnswerValidation,
                system_prompt=(
                    "You validate a student's short answer in a CV intake bot. "
                    "If they are saying they do NOT have it, set is_valid=True, is_negative_skip=True. "
                    "If the answer is gibberish or missing key info for the step, set is_valid=False and give a 1-sentence feedback in the requested language."
                ),
            )
            res = await agent.run(f"step={step}, lang={lang}, user_text={cleaned}")
            return res.output
        except Exception:
            pass

    return AnswerValidation(is_valid=True, is_negative_skip=False, cleaned_value=cleaned)

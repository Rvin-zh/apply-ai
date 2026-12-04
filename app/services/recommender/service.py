import re

from pydantic import BaseModel, Field
from pydantic_ai import Agent

from app.core.config import settings
from app.core.cost_control import cost_tracker
from app.core.logging import logger
from app.prompts.recommendation_prompts import build_recommendation_system_prompt
from app.services.drafting.agents import SectionedDraft, materialize_through_doc_editor


class RecommendationOutput(BaseModel):
    professor_name_en: str = Field(description="English transliterated professor name, e.g. 'Dr. Amanj Khoramian'.")
    professor_title_en: str = Field(description="English academic title & department, e.g. 'Assistant Professor, Department of Computer Engineering'.")
    sections: dict[str, list[tuple[str, str]]] = Field(
        description="Mapping of section_id (salutation, p1, p2, p3, p4, closing) -> list of (initial_sentence, revised_humanized_sentence) pairs in English."
    )


def create_recommender_agent(model: str | None = None) -> Agent[None, RecommendationOutput]:
    """Create the dedicated PydanticAI Professor Recommendation Letter agent."""
    return Agent(
        model or settings.llm_default_model,
        output_type=RecommendationOutput,
        system_prompt=build_recommendation_system_prompt(),
    )


async def generate_recommendation_document(
    prompt_context: str,
    metadata: dict[str, str],
    user_id: str = "default",
    draft_override: SectionedDraft | None = None,
) -> tuple[dict, str, dict]:
    """Generate and humanize a faculty Recommendation Letter in English through InProcessDocEditor."""
    final_meta = dict(metadata)
    if draft_override is not None:
        draft = draft_override
    else:
        cost_tracker.check_budget(user_id)
        model_name = settings.llm_default_model
        agent = create_recommender_agent(model_name)
        result = await agent.run(
            f"Draft a clear, natural, human-sounding 280-340 word English faculty recommendation letter (sections: salutation, p1, p2, p3, p4, closing) using only these verified facts. Do NOT mention any destination university or specific target programme, and never use 'without reservation':\n{prompt_context}"
        )
        usage = result.usage
        cost_tracker.record_usage(user_id, model_name, usage.input_tokens or 0, usage.output_tokens or 0)
        out = result.output
        if out.professor_name_en:
            final_meta["name"] = out.professor_name_en
        if out.professor_title_en:
            cleaned_title = re.sub(r"\s*\((?:academic\s+rank\s+)?not\s+provided\)", "", out.professor_title_en, flags=re.IGNORECASE).strip(" ,-")
            if cleaned_title and "not provided" not in cleaned_title.lower() and "unknown" not in cleaned_title.lower():
                final_meta["contact"] = cleaned_title
        draft = SectionedDraft(sections=out.sections)

    editor, stats = materialize_through_doc_editor(draft, final_meta)
    if draft_override is None and stats["total_words"] < 250:
        try:
            cost_tracker.check_budget(user_id)
            exp_res = await agent.run(
                f"The previous draft was only {stats['total_words']} words. "
                f"Expand p1, p2, p3, and p4 slightly to reach 280-330 words total in simple, natural human prose using ONLY these verified facts, "
                f"keeping the exact academic rank and 'To Whom It May Concern,' with zero destination university or target programme names, and never using 'without reservation':\n{prompt_context}"
            )
            u2 = exp_res.usage
            cost_tracker.record_usage(user_id, model_name, u2.input_tokens or 0, u2.output_tokens or 0)
            exp_draft = SectionedDraft(sections=exp_res.output.sections)
            exp_editor, exp_stats = materialize_through_doc_editor(exp_draft, final_meta)
            if exp_stats["total_words"] > stats["total_words"]:
                editor, stats = exp_editor, exp_stats
        except Exception:
            pass
    logger.info("recommendation_generated user=%s words=%d clean=%s", user_id, stats["total_words"], stats["is_clean"])
    return editor.to_dict(), editor.render_plain_text(), stats

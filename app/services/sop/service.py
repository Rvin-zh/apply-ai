from pydantic_ai import Agent

from app.core.config import settings
from app.core.cost_control import cost_tracker
from app.core.logging import logger
from app.prompts.sop_prompts import build_sop_system_prompt
from app.services.drafting.agents import SectionedDraft, materialize_through_doc_editor


def create_sop_agent(model: str | None = None) -> Agent[None, SectionedDraft]:
    """Create the dedicated PydanticAI Statement of Purpose drafting agent."""
    return Agent(
        model or settings.llm_default_model,
        output_type=SectionedDraft,
        system_prompt=build_sop_system_prompt(),
    )


async def generate_sop_document(
    prompt_context: str,
    metadata: dict[str, str],
    user_id: str = "default",
    draft_override: SectionedDraft | None = None,
) -> tuple[dict, str, dict]:
    """Generate and humanize an SOP through InProcessDocEditor with cost tracking."""
    if draft_override is not None:
        draft = draft_override
    else:
        cost_tracker.check_budget(user_id)
        model_name = settings.llm_default_model
        agent = create_sop_agent(model_name)
        result = await agent.run(f"Draft a 1-page SOP using only these verified facts:\n{prompt_context}")
        usage = result.usage
        cost_tracker.record_usage(user_id, model_name, usage.input_tokens or 0, usage.output_tokens or 0)
        draft = result.output

    editor, stats = materialize_through_doc_editor(draft, metadata)
    logger.info("sop_generated user=%s words=%d clean=%s", user_id, stats["total_words"], stats["is_clean"])
    return editor.to_dict(), editor.render_plain_text(), stats

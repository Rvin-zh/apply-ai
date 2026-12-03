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
        result = await agent.run(f"Draft a rich, natural 520-620 word 1-page SOP using only these verified facts:\n{prompt_context}")
        usage = result.usage
        cost_tracker.record_usage(user_id, model_name, usage.input_tokens or 0, usage.output_tokens or 0)
        draft = result.output

    editor, stats = materialize_through_doc_editor(draft, metadata)
    if draft_override is None and stats["total_words"] < 460:
        try:
            cost_tracker.check_budget(user_id)
            exp_res = await agent.run(
                f"The previous SOP draft was only {stats['total_words']} words, which is too short. "
                f"Expand each paragraph with concrete technical detail from the verified facts so the total is 520-620 words (still fitting 1 page), "
                f"keeping a natural human voice and all rules:\n{prompt_context}"
            )
            u2 = exp_res.usage
            cost_tracker.record_usage(user_id, model_name, u2.input_tokens or 0, u2.output_tokens or 0)
            exp_editor, exp_stats = materialize_through_doc_editor(exp_res.output, metadata)
            if exp_stats["total_words"] > stats["total_words"]:
                editor, stats = exp_editor, exp_stats
        except Exception:
            pass
    logger.info("sop_generated user=%s words=%d clean=%s", user_id, stats["total_words"], stats["is_clean"])
    return editor.to_dict(), editor.render_plain_text(), stats


async def draft_sop_step_ai_answer(
    step_tag: str,
    fact_summary: str,
    target_uni: str,
    uni_context: str,
    user_id: str = "default",
    lang: str = "en",
) -> str:
    """Draft a realistic, human-sounding 2-3 sentence answer for a single SOP intake step."""
    if not (settings.openai_api_key or settings.gemini_api_key):
        return "Focused on evaluating and scaling reliable machine learning systems based on my prior engineering projects."
    cost_tracker.check_budget(user_id)
    model_name = settings.llm_default_model
    step_desc = {
        "question": "Core technical or research problem the applicant wants to investigate in graduate school, grounded in their real CV projects.",
        "proof": "Strongest 1-2 projects or research/work experiences from their CV and their concrete personal contribution/results.",
        "fit": f"Why {target_uni} fits: pick 2-3 specific courses, labs, or professors from the provided university context and explain the technical connection (do NOT claim to have read a paper).",
        "goal": f"Specific post-graduation research or engineering goal after completing the degree at {target_uni}.",
    }.get(step_tag, "SOP step answer")
    agent = Agent(
        model_name,
        output_type=str,
        system_prompt=(
            "You help a graduate applicant draft a short, authentic, human-sounding answer (2-3 plain sentences) for one SOP intake question.\n"
            f"Write in {'Persian' if lang == 'fa' else 'English'}. Sound like a thoughtful human student, never robotic or boastful. "
            "Use ONLY facts from the applicant's CV and university context; NEVER invent metrics or fake papers."
        ),
    )
    res = await agent.run(
        f"Question focus: {step_desc}\nTarget University: {target_uni}\nUniversity Context:\n{uni_context}\nApplicant CV:\n{fact_summary}"
    )
    u = res.usage
    cost_tracker.record_usage(user_id, model_name, u.input_tokens or 0, u.output_tokens or 0)
    return res.output.strip()

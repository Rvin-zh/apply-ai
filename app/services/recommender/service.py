import re

from pydantic import BaseModel, Field
from pydantic_ai import Agent
from pydantic_ai.usage import UsageLimits

from app.core.config import settings
from app.core.cost_control import cost_tracker
from app.core.logging import logger
from app.prompts.recommendation_prompts import build_recommendation_planner_prompt, build_recommendation_system_prompt
from app.services.drafting.agents import SectionedDraft, materialize_through_doc_editor
from app.services.drafting.doc_engine import InProcessDocEditor, attach_doc_editor_tools


class RecommendationPlan(BaseModel):
    professor_name_en: str = Field(description="English transliterated professor name, e.g. 'Dr. Amanj Khoramian'.")
    professor_title_en: str = Field(description="English academic title & department, e.g. 'Associate Professor, Faculty of Engineering'.")
    paragraph_outline: dict[str, str] = Field(description="Plan for p1, p2, p3, p4.")


def create_recommender_agent(model: str | None = None) -> Agent[InProcessDocEditor, str]:
    """Create the tool-enabled PydanticAI Professor Recommendation Letter agent."""
    agent: Agent[InProcessDocEditor, str] = Agent(
        model or settings.llm_default_model,
        deps_type=InProcessDocEditor,
        output_type=str,
        system_prompt=build_recommendation_system_prompt(),
    )
    attach_doc_editor_tools(agent)
    return agent


async def generate_recommendation_document(
    prompt_context: str,
    metadata: dict[str, str],
    user_id: str = "default",
    draft_override: SectionedDraft | None = None,
) -> tuple[dict, str, dict]:
    """2-chain Recommendation generation: Planner (Chain 1) -> Tool-driven DocEditor + Humanizer/Sepia loop (Chain 2)."""
    final_meta = dict(metadata)
    if draft_override is not None:
        editor, stats = materialize_through_doc_editor(draft_override, final_meta)
        logger.info("recommendation_generated user=%s words=%d clean=%s", user_id, stats["total_words"], stats["is_clean"])
        return editor.to_dict(), editor.render_plain_text(), stats

    cost_tracker.check_budget(user_id)
    model_name = settings.llm_default_model

    # Chain 1: Professor Normalization & Paragraph Planner
    plan_text = ""
    try:
        planner = Agent(model_name, output_type=RecommendationPlan, system_prompt=build_recommendation_planner_prompt())
        plan_res = await planner.run(f"Plan a 260-310 word Recommendation Letter from these facts:\n{prompt_context}")
        pu = plan_res.usage
        cost_tracker.record_usage(user_id, model_name, pu.input_tokens or 0, pu.output_tokens or 0)
        plan = plan_res.output
        if plan.professor_name_en:
            final_meta["name"] = plan.professor_name_en
        if plan.professor_title_en:
            cleaned_title = re.sub(r"\s*\((?:academic\s+rank\s+)?not\s+provided\)", "", plan.professor_title_en, flags=re.IGNORECASE).strip(" ,-")
            if cleaned_title and "not provided" not in cleaned_title.lower() and "unknown" not in cleaned_title.lower():
                final_meta["contact"] = cleaned_title
        plan_text = f"\nREC_PLAN:\nProfessor: {final_meta.get('name')} ({final_meta.get('contact')})\nOutline: {plan.paragraph_outline}"
    except Exception:
        pass

    # Chain 2: Tool-Driven Drafting & Humanizer/Sepia Revision
    editor = InProcessDocEditor()
    for k, v in final_meta.items():
        editor.set_meta(k, v)

    agent = create_recommender_agent(model_name)
    res = await agent.run(
        f"Draft and polish a 260-310 word Recommendation Letter using the doc_editor tools (`add_paragraph`, `get_stats`, `edit_sentence`).\n"
        f"{prompt_context}{plan_text}",
        deps=editor,
        usage_limits=UsageLimits(request_limit=80),
    )
    u = res.usage
    cost_tracker.record_usage(user_id, model_name, u.input_tokens or 0, u.output_tokens or 0)

    # Polish pass if empty, flags, flat_runs, or short length remain
    st = editor.stats()
    if st.total_words == 0 or not any(editor.sections.values()) or not st.is_clean or st.total_words < 245:
        try:
            cost_tracker.check_budget(user_id)
            empty_notice = (
                "CRITICAL: The recommendation letter body is currently EMPTY (`0` words). You MUST populate sections (`salutation`, `p1`-`p4`, `closing`) using `add_paragraph` BEFORE polishing.\n"
                if st.total_words == 0 or not any(editor.sections.values())
                else ""
            )
            polish_res = await agent.run(
                f"{empty_notice}Call `get_document()` and `get_stats()`. Current stats: words={st.total_words}, flat_runs={st.flat_runs}, flags={st.flags}, is_clean={st.is_clean}. "
                f"Use `edit_sentence` (and `add_sentence` on p2/p3 if under 250 words) while strictly preserving professor names, academic ranks, course names, and verified facts.\n"
                f"VERIFIED FACTS:\n{prompt_context[:2500]}",
                deps=editor,
                usage_limits=UsageLimits(request_limit=50),
            )
            u2 = polish_res.usage
            cost_tracker.record_usage(user_id, model_name, u2.input_tokens or 0, u2.output_tokens or 0)
            st = editor.stats()
        except Exception:
            pass

    if st.total_words < 40 or not any(editor.sections.values()):
        raise RuntimeError("Recommendation generation produced an empty or incomplete body; please retry.")

    stats = {
        "total_words": st.total_words,
        "add_count": st.add_count,
        "edit_count": st.edit_count,
        "flat_runs": st.flat_runs,
        "flags": st.flags,
        "is_clean": st.is_clean,
    }
    logger.info("recommendation_generated user=%s words=%d clean=%s", user_id, stats["total_words"], stats["is_clean"])
    return editor.to_dict(), editor.render_plain_text(), stats

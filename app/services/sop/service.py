from pydantic import BaseModel, Field
from pydantic_ai import Agent
from pydantic_ai.usage import UsageLimits

from app.core.config import settings
from app.core.cost_control import cost_tracker
from app.core.logging import logger
from app.prompts.sop_prompts import build_sop_planner_prompt, build_sop_system_prompt
from app.services.drafting.agents import SectionedDraft, materialize_through_doc_editor
from app.services.drafting.doc_engine import InProcessDocEditor, attach_doc_editor_tools


class SOPPlan(BaseModel):
    normalized_university: str = Field(description="Properly capitalized target university name, e.g. 'TU Berlin'.")
    filtered_courses_and_labs: list[str] = Field(default_factory=list, description="Only courses/labs genuinely relevant to the student's target CS/AI/engineering field.")
    filtered_professors: list[str] = Field(default_factory=list, description="Only professors whose research genuinely matches the student's target field; empty if none match.")
    paragraph_outline: dict[str, str] = Field(description="Concrete plan for p1, p2, p3, p4, p5.")


def create_sop_agent(model: str | None = None) -> Agent[InProcessDocEditor, str]:
    """Create the tool-enabled PydanticAI Statement of Purpose drafting & Humanizer agent."""
    agent: Agent[InProcessDocEditor, str] = Agent(
        model or settings.llm_default_model,
        deps_type=InProcessDocEditor,
        output_type=str,
        system_prompt=build_sop_system_prompt(),
    )
    attach_doc_editor_tools(agent)
    return agent


async def generate_sop_document(
    prompt_context: str,
    metadata: dict[str, str],
    user_id: str = "default",
    draft_override: SectionedDraft | None = None,
) -> tuple[dict, str, dict]:
    """2-chain SOP generation: Planner (Chain 1) -> Tool-driven DocEditor + Humanizer/Sepia loop (Chain 2)."""
    final_meta = dict(metadata)
    if draft_override is not None:
        editor, stats = materialize_through_doc_editor(draft_override, final_meta)
        logger.info("sop_generated user=%s words=%d clean=%s", user_id, stats["total_words"], stats["is_clean"])
        return editor.to_dict(), editor.render_plain_text(), stats

    cost_tracker.check_budget(user_id)
    model_name = settings.llm_default_model

    # Chain 1: Strategic Planner & Off-Topic Filter
    plan_text = ""
    try:
        planner = Agent(model_name, output_type=SOPPlan, system_prompt=build_sop_planner_prompt())
        plan_res = await planner.run(f"Plan a 1-page SOP from these verified facts:\n{prompt_context}")
        pu = plan_res.usage
        cost_tracker.record_usage(user_id, model_name, pu.input_tokens or 0, pu.output_tokens or 0)
        plan = plan_res.output
        if plan.normalized_university:
            final_meta["recipient"] = f"Admissions Committee, {plan.normalized_university}"
        plan_text = (
            f"\nSOP_PLAN:\nUniversity: {plan.normalized_university}\n"
            f"Relevant Courses/Labs: {plan.filtered_courses_and_labs}\n"
            f"Relevant Professors: {plan.filtered_professors}\n"
            f"Outline: {plan.paragraph_outline}"
        )
    except Exception:
        pass

    # Chain 2: Tool-Driven Drafting & Humanizer/Sepia Revision
    editor = InProcessDocEditor()
    for k, v in final_meta.items():
        editor.set_meta(k, v)

    agent = create_sop_agent(model_name)
    res = await agent.run(
        f"Draft and polish a 480-560 word 1-page SOP using the doc_editor tools (`add_paragraph`, `get_stats`, `edit_sentence`).\n"
        f"{prompt_context}{plan_text}",
        deps=editor,
        usage_limits=UsageLimits(request_limit=80),
    )
    u = res.usage
    cost_tracker.record_usage(user_id, model_name, u.input_tokens or 0, u.output_tokens or 0)

    # Polish pass if empty, flags, flat_runs, or short length remain
    st = editor.stats()
    if st.total_words == 0 or not any(editor.sections.values()) or not st.is_clean or st.total_words < 440:
        try:
            cost_tracker.check_budget(user_id)
            empty_notice = (
                "CRITICAL: The document body is currently EMPTY (`0` words). You MUST call `add_paragraph` for `p1` through `p5` grounded in the applicant evidence below BEFORE calling `edit_sentence`.\n"
                if st.total_words == 0 or not any(editor.sections.values())
                else ""
            )
            polish_res = await agent.run(
                f"{empty_notice}Call `get_document()` and `get_stats()`. Current stats: words={st.total_words}, flat_runs={st.flat_runs}, flags={st.flags}, is_clean={st.is_clean}. "
                f"Use `edit_sentence` (and `add_sentence` / `add_paragraph` if under 460 words) while strictly preserving applicant names, academic ranks, numbers, and programme titles.\n"
                f"APPLICANT EVIDENCE (ground every factual claim here):\n{prompt_context[:3500]}",
                deps=editor,
            )
            u2 = polish_res.usage
            cost_tracker.record_usage(user_id, model_name, u2.input_tokens or 0, u2.output_tokens or 0)
            st = editor.stats()
        except Exception:
            pass

    if st.total_words < 50 or not any(editor.sections.values()):
        raise RuntimeError("SOP generation produced an empty or incomplete body; please retry.")

    stats = {
        "total_words": st.total_words,
        "add_count": st.add_count,
        "edit_count": st.edit_count,
        "flat_runs": st.flat_runs,
        "flags": st.flags,
        "is_clean": st.is_clean,
    }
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
        "fit": f"Why {target_uni} fits: pick 2-3 specific courses, labs, or professors from the provided university context that genuinely match CS/AI (ignore off-topic entries) and explain the technical connection.",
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

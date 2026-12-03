import re

from pydantic import BaseModel, Field
from pydantic_ai import Agent

from app.core.config import settings
from app.prompts.recommendation_prompts import build_recommendation_system_prompt
from app.prompts.sop_prompts import build_sop_system_prompt
from app.services.drafting.doc_engine import ABBREV_PATTERN, InProcessDocEditor, is_single_sentence


class SectionedDraft(BaseModel):
    """Structured sentence-by-sentence draft with initial and de-AI revised sentences."""

    sections: dict[str, list[tuple[str, str]]] = Field(
        description="Mapping of section_id -> list of (initial_sentence, revised_humanized_sentence) pairs."
    )


def create_sop_agent(model: str | None = None) -> Agent[None, SectionedDraft]:
    return Agent(
        model or settings.llm_default_model,
        output_type=SectionedDraft,
        system_prompt=build_sop_system_prompt(),
    )


def create_recommendation_agent(model: str | None = None) -> Agent[None, SectionedDraft]:
    return Agent(
        model or settings.llm_default_model,
        output_type=SectionedDraft,
        system_prompt=build_recommendation_system_prompt(),
    )


def _to_single_sentences(text: str) -> list[str]:
    """Split multi-sentence LLM output into individual single sentences for InProcessDocEditor."""
    cleaned = " ".join(text.strip().splitlines()).strip()
    if not cleaned:
        return []
    ok, _ = is_single_sentence(cleaned)
    if ok:
        return [cleaned]
    masked = ABBREV_PATTERN.sub(lambda m: m.group(0).replace(".", "<DOT>"), cleaned)
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Za-z0-9\"'(])", masked)
    return [p.replace("<DOT>", ".").strip() for p in parts if p.strip()]


def materialize_through_doc_editor(
    draft: SectionedDraft,
    metadata: dict[str, str],
) -> tuple[InProcessDocEditor, dict]:
    """Run every sentence through InProcessDocEditor (add_sentence -> edit_sentence -> stats)."""
    editor = InProcessDocEditor()
    for k, v in metadata.items():
        editor.set_meta(k, v)

    for sec_id, pairs in draft.sections.items():
        for initial, revised in pairs:
            init_sents = _to_single_sentences(initial)
            rev_sents = _to_single_sentences(revised)
            for i, init_s in enumerate(init_sents):
                idx = editor.add_sentence(sec_id, init_s)
                rev_s = rev_sents[i] if i < len(rev_sents) else (rev_sents[-1] if rev_sents else init_s)
                if init_s.strip() != rev_s.strip():
                    try:
                        editor.edit_sentence(sec_id, idx, rev_s)
                    except ValueError:
                        pass

    st = editor.stats()
    return editor, {
        "total_words": st.total_words,
        "add_count": st.add_count,
        "edit_count": st.edit_count,
        "flat_runs": st.flat_runs,
        "flags": st.flags,
        "is_clean": st.is_clean,
    }

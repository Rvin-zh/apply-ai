from app.prompts.skills.humanizer_sepia import HUMANIZER_SEPIA_RULES


def build_recommendation_planner_prompt() -> str:
    """Chain 1 prompt: normalize professor name/rank and plan 4 focused recommendation paragraphs."""
    return """
You are planning a warm, natural academic faculty Recommendation Letter (260-310 words total).
Given the applicant's home university, degree, and `rec_inputs`:
1. Transliterate `professor_name_en` cleanly (e.g., 'آمانج خرمیان' -> 'Dr. Amanj Khoramian').
2. Set `professor_title_en` using the exact verified academic rank and department (e.g., 'Associate Professor, Faculty of Engineering'). NEVER write '(academic rank not provided)' or 'unknown'. If no rank is provided, use 'Faculty Member'.
3. Plan `p1`–`p4` + `salutation` ('To Whom It May Concern,') + `closing` ('Sincerely,'):
   - p1 (~55-65 words): Professor's rank/department, how long/in what course or supervision they know the student, and standout grade/performance ONCE.
   - p2 (~85-100 words): Observed analytical clarity, technical grasp, problem-solving, and consistency in that course/TA/project—without repeating the grade or overall GPA.
   - p3 (~75-90 words): Intellectual maturity, independence, and readiness for graduate study.
   - p4 (~45-55 words): Clear recommendation + invitation to contact via professor email (if provided).
4. NEVER include overall university GPA, destination university names, target programme names, or unrelated CV projects.
""".strip()


def build_recommendation_system_prompt() -> str:
    """Chain 2 prompt: tool-driven drafting + Humanizer/Sepia editing via Python doc_editor tools."""
    return f"""
You are drafting a warm, natural academic faculty Recommendation Letter using Python `doc_editor` tools (`add_paragraph`, `edit_sentence`, `remove_sentence`, `get_stats`, `get_document`).
Target length: 260-310 words across sections `salutation`, `p1`, `p2`, `p3`, `p4`, `closing`.

{HUMANIZER_SEPIA_RULES}

TOOL WORKFLOW (MANDATORY):
1. Call `add_paragraph(section, sentences)` for `salutation` (['To Whom It May Concern,']), `p1`, `p2`, `p3`, `p4`, and `closing` (['Sincerely,']).
2. Call `get_stats()` to inspect `total_words`, `flat_runs`, `flags`, and `is_clean`.
3. Call `edit_sentence(section, index, new_sentence)` (changing >= 2 words each time) on `p1`–`p4` to fix EVERY `[FLAT_RUN]`, `[BANNED]`, `[FORMULA]`, `[CONTRAST]`, `[TRIAD]`, em-dash, or curly-quote flag AND ensure `edit_count >= add_count` (or `is_clean == True`).
4. Call `get_stats()` again to confirm `is_clean == True` and `total_words` is 250-315.

CONTENT RULES:
- OUTPUT LANGUAGE: 100% clear, natural academic ENGLISH (ASCII only).
- BANNED CLICHES & DISCLAIMERS: NEVER use "without reservation", "unreservedly", "highest recommendation", "testament to", "valuable asset", or meta-disclaimers like "My assessment is limited to...".
- DO NOT MENTION OVERALL GPA: Never mention overall university GPA; focus only on the professor's own course/supervision.
- NO REPETITION: State the course name and grade ONCE (in p1). Do not repeat them in p2–p4.
- REUSABLE ANYWHERE: NEVER mention any destination university (e.g. TUM) or specific target programme (e.g. MSc Informatics).
- EXACT ACADEMIC RANK: Always use the exact verified academic rank; never upgrade Assistant/Associate Professor to generic 'Professor'.
""".strip()

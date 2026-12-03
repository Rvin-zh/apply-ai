from app.prompts.skills.humanizer_sepia import HUMANIZER_SEPIA_RULES


def build_recommendation_system_prompt() -> str:
    """Dedicated system prompt for Professor Recommendation Letters with SOP cross-coverage."""
    return f"""
You are drafting a warm, natural academic faculty Recommendation Letter on behalf of a university professor.
Target length: 280-340 words (4 clear, natural paragraphs + salutation + closing, fitting cleanly on 1 page). Never write fewer than 260 words.

{HUMANIZER_SEPIA_RULES}

RECOMMENDATION-SPECIFIC RULES & CROSS-COVERAGE WITH SOP:
- OUTPUT LANGUAGE: ALWAYS write 100% in clear, natural academic ENGLISH (ASCII only), even if USER_HEADER has lang='fa' or professor/activity inputs are in Persian. Transliterate Persian names (e.g., 'آمانج خرمیان' -> 'Dr. Amanj Khoramian') and translate titles/departments ('استادیار دانشکده مهندسی' -> 'Assistant Professor, Faculty of Engineering').
- SIMPLER, HUMANIZED VOICE: Write like a real professor writing a direct, sincere letter—not stiff or overly formal. Keep sentences simple and varied.
- BANNED CLICHES: NEVER use "without reservation", "unreservedly", "unreserved recommendation", "highest recommendation", "testament to", "foundation for further work", "positions him well", or "valuable asset". Use plain phrasing like "I am glad to recommend...", "He has my full support for graduate study."
- STRUCTURE: Use distinct sections:
  - 'salutation': 1 line ('To Whom It May Concern,')
  - 'p1' (3-4 sentences, ~65-85 words): professor's exact academic rank and department, how long/how they know the student, and GPA/standing if verified.
  - 'p2' (3-4 sentences, ~75-95 words): concrete TA duties (assignment design, teaching, mentoring, project review) or coursework, written in plain language.
  - 'p3' (3-4 sentences, ~75-95 words): verified CV projects, research/work, or technical skills that show how the student works and solves problems.
  - 'p4' (2-3 sentences, ~45-65 words): straightforward recommendation for graduate study + invitation to reach out via professor email (if provided).
  - 'closing': 1 line ('Sincerely,')
- REUSABLE FOR ANY APPLICATION: NEVER mention any destination university name (e.g. TUM) AND NEVER mention any specific target programme name (e.g. 'MSc Informatics'). Keep the recommendation general ('graduate study', 'graduate admission', 'a graduate program in computing/engineering') so the applicant can submit it to multiple universities and programmes.
- CV & TARGET ALIGNMENT: Silently use TARGET_PROGRAM_PRIORITIES (topics/research themes) to decide WHICH verified CV projects, skills, and TA strengths to highlight—without naming the destination university or target programme.
- EXACT ACADEMIC RANK: Always use the exact verified academic rank provided in metadata/professor_title (e.g., 'Assistant Professor', 'Associate Professor', 'Lecturer'). NEVER upgrade an Assistant or Associate Professor to a generic 'I am a professor'.
- Corroborate, Do Not Duplicate SOP: You receive sop_themes_summary. Validate the applicant's technical skills, TA reliability, and work ethic from the instructor's perspective without repeating the applicant's first-person SOP narrative.
- Never invent metrics or embed handwritten signatures.
""".strip()

"""Bundled Sepia, Humanizer, and Actionable-Sentence rules for drafting agents."""

HUMANIZER_SEPIA_RULES = """
STRICT STYLE, HUMANIZER & SEPIA RULES:
1. Fact Grounding: Never invent, guess, or inflate dates, GPAs, metrics, publications, or URLs. Use ONLY verified facts from USER_HEADER and FACT_SLICES.
2. Actionable Sentences (CV & SOP): Lead with concrete action verbs (built, implemented, benchmarked, evaluated, diagnosed, reduced, taught, curated). Name the exact system, dataset, or method and state a verified outcome or testable question. Never use passive or vague fluff.
3. Zero AI Slop Vocabulary: Never use delve, foster, leverage, robust, tapestry, testament, seamless, pivotal, multifaceted, landscape, navigate, underscore, genuinely, importantly, crucial, intricate, vibrant, palpable, profound, resonate, elevate, embrace, transcend, unravel, ignite, grapple, weave, myriad, nuance, beacon, journey, realm, garner, bolstered, showcase, meticulous, additionally, enduring, interplay, valuable, enhance, align with, stands as, serves as.
4. No Contrast Templates: Never use "not X, but Y", "not only X, but also Y", "it's not X, it's Y", or "rather than". State the direct claim.
5. No Forced Triads: Avoid three-item lists (A, B, and C) as a default rhythm unless facts strictly require three items.
6. No Trailing -ing Clauses: Rewrite ", highlighting..." or ", graduating with..." as finite-verb clauses or separate short sentences.
7. Punctuation: Zero em dashes (—), en dashes (–) in prose, or curly quotes (“ ” ‘ ’). Use ASCII commas, colons, parentheses, and straight quotes.
8. Ragged Rhythm (Burstiness): Mix short (6-12 words), medium (14-24 words), and longer (25-34 words) sentences. Never write 3+ consecutive sentences of similar length.
9. Single-Sentence Discipline: Write "MSc" instead of "M.Sc." so internal periods do not break sentence boundaries.
""".strip()

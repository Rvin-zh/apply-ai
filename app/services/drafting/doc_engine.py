"""In-process doc_editor.py engine enforcing single-sentence additions, >=2 word edits, and Sepia/Humanizer stats."""

import difflib
import re
from dataclasses import dataclass, field

ABBREV_PATTERN = re.compile(r"\b(?:Dr|Prof|Mr|Ms|Mrs|Sr|Jr|St|No|Fig|Eq|al)\.")

BANNED_WORDS = [
    "delve", "foster", "fosters", "fostered", "fostering",
    "leverage", "leverages", "leveraged", "leveraging",
    "robust", "tapestry", "testament", "seamless", "seamlessly",
    "pivotal", "multifaceted", "landscape", "navigate", "navigating",
    "underscore", "underscores", "underscored", "underscoring",
    "genuinely", "importantly", "crucial", "intricate", "intricacies",
    "vibrant", "palpable", "profound", "resonate", "resonates",
    "elevate", "embrace", "transcend", "unravel", "ignite", "grapple",
    "weave", "weaving", "myriad", "nuance", "nuanced", "beacon",
    "journey", "realm", "garner", "bolstered", "showcase", "showcasing",
    "meticulous", "meticulously", "additionally", "enduring", "interplay",
    "quietly", "valuable", "enhance", "enhancing", "kaleidoscope",
    "symphony", "camaraderie", "solace", "resilience", "fleeting", "bustling",
]

FORMULA_PHRASES = [
    "align with", "aligns with", "paving the way", "it's important to note",
    "it is important to note", "it's worth noting", "it is worth noting",
    "stands as", "serves as", "functions as", "operates as",
    "highlighting", "emphasizing", "symbolizing", "cultivating", "encompassing",
    "the real question is", "at its core", "what really matters", "fundamentally",
    "in a world of", "in a world where", "cautionary tale", "bottom line:",
]

CONTRAST_PATTERNS = [
    re.compile(r"\bnot only\b.*?\bbut\b", re.IGNORECASE),
    re.compile(r"\bnot just\b.*?\bbut\b", re.IGNORECASE),
    re.compile(r"\bnot merely\b.*?\bbut\b", re.IGNORECASE),
    re.compile(r"\bit(?:'s| is) not\b.*?\bit(?:'s| is)\b", re.IGNORECASE),
    re.compile(r"\bnot\s+[^,.]+,\s*but\b", re.IGNORECASE),
    re.compile(r"\brather than\b", re.IGNORECASE),
]

TRIAD_PATTERN = re.compile(
    r"\b[A-Za-z0-9'-]+(?:\s+[A-Za-z0-9'-]+){0,4},\s+"
    r"[A-Za-z0-9'-]+(?:\s+[A-Za-z0-9'-]+){0,4},\s+and\s+"
    r"[A-Za-z0-9'-]+(?:\s+[A-Za-z0-9'-]+){0,4}"
)


def is_single_sentence(text: str) -> tuple[bool, str]:
    cleaned = text.strip()
    if not cleaned:
        return False, "Sentence cannot be empty."
    if "\n" in cleaned or "\r" in cleaned:
        return False, "Sentence must not contain line breaks."
    masked = ABBREV_PATTERN.sub("ABBR", cleaned)
    boundary = re.search(r"[.!?][\"')\]]?\s+[A-Za-z0-9\"'(]", masked)
    if boundary:
        return False, "Input appears to contain multiple sentences."
    return True, ""


def tokenize_words(text: str) -> list[str]:
    return re.findall(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*", text.lower())


def count_word_changes(old_text: str, new_text: str) -> int:
    old_tokens = tokenize_words(old_text)
    new_tokens = tokenize_words(new_text)
    matcher = difflib.SequenceMatcher(None, old_tokens, new_tokens)
    return sum(max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in matcher.get_opcodes() if tag != "equal")


@dataclass
class DocStats:
    total_words: int
    add_count: int
    edit_count: int
    flat_runs: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)

    @property
    def is_clean(self) -> bool:
        return not self.flat_runs and not self.flags and self.edit_count >= self.add_count


class InProcessDocEditor:
    """In-process equivalent of doc_editor.py for high-speed PydanticAI drafting loops."""

    def __init__(self) -> None:
        self.metadata: dict[str, str] = {}
        self.section_order: list[str] = []
        self.sections: dict[str, list[str]] = {}
        self.add_count = 0
        self.edit_count = 0

    def set_meta(self, key: str, value: str) -> None:
        self.metadata[key] = value

    def add_sentence(self, section: str, sentence: str) -> int:
        s = sentence.strip()
        ok, err = is_single_sentence(s)
        if not ok:
            raise ValueError(err)
        if section not in self.sections:
            self.sections[section] = []
            self.section_order.append(section)
        self.sections[section].append(s)
        self.add_count += 1
        return len(self.sections[section]) - 1

    def edit_sentence(self, section: str, index: int, new_sentence: str) -> None:
        s = new_sentence.strip()
        ok, err = is_single_sentence(s)
        if not ok:
            raise ValueError(err)
        old = self.sections[section][index]
        if count_word_changes(old, s) < 2:
            raise ValueError("edit_sentence requires changing at least 2 words.")
        self.sections[section][index] = s
        self.edit_count += 1

    def stats(self) -> DocStats:
        total_words = 0
        flat_runs: list[str] = []
        flags: list[str] = []

        for sec in self.section_order:
            sents = self.sections[sec]
            lengths = [len(tokenize_words(s)) for s in sents]
            total_words += sum(lengths)

            for i in range(len(lengths) - 2):
                window = lengths[i : i + 3]
                if max(window) - min(window) <= 3:
                    flat_runs.append(f"{sec}:{i}-{i+2} ({window})")

            for idx, sent in enumerate(sents):
                low = sent.lower()
                for bw in BANNED_WORDS:
                    if re.search(rf"\b{re.escape(bw)}\b", low):
                        flags.append(f"{sec}[{idx}]: banned '{bw}'")
                for fp in FORMULA_PHRASES:
                    if fp in low:
                        flags.append(f"{sec}[{idx}]: formula '{fp}'")
                for cp in CONTRAST_PATTERNS:
                    if cp.search(sent):
                        flags.append(f"{sec}[{idx}]: contrast pattern")
                if TRIAD_PATTERN.search(sent):
                    flags.append(f"{sec}[{idx}]: forced triad")
                if "—" in sent or "–" in sent:
                    flags.append(f"{sec}[{idx}]: em/en dash")
                if any(q in sent for q in ("“", "”", "‘", "’")):
                    flags.append(f"{sec}[{idx}]: curly quote")

        return DocStats(
            total_words=total_words,
            add_count=self.add_count,
            edit_count=self.edit_count,
            flat_runs=flat_runs,
            flags=flags,
        )

    def to_dict(self) -> dict:
        return {
            "metadata": self.metadata,
            "section_order": self.section_order,
            "sections": self.sections,
        }

    def render_plain_text(self) -> str:
        return "\n\n".join(" ".join(self.sections[sec]) for sec in self.section_order if self.sections[sec])

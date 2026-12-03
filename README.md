# ApplyAI

PydanticAI Academic Application Assistant for **CVs**, **Statements of Purpose (SOP)**, and **Faculty Recommendation Letters**, available as a bilingual (**English / فارسی**) Telegram bot (`aiogram` v3) and a FastAPI backend.

## Features

- **Target University & Programme Discovery**: Normalizes typos/abbreviations, discovers up to 10 relevant degree programmes (`BSc` / `MSc` / `PhD`), and caches researched courses, labs, professors, and priorities in SQLite.
- **Zero-LLM CV Parsing & 100-Point Evaluation**: Deterministic PDF/DOCX CV extraction (`pymupdf` / `pdfplumber` / `python-docx`), hybrid lexical + rubric scoring against the target programme, and guided step-by-step CV improvement with ligature-safe ReportLab PDF output.
- **4-Step Statement of Purpose (SOP) Builder**: Collects core technical question, strongest proof, university fit (displaying researched courses, labs, and professors), and post-graduation goal one question at a time, then drafts a humanized 1-page English SOP PDF.
- **Editable `.docx` Recommendation Letters**:
  - Fetches and verifies the home university's official seal/logo, campus address, postal code, and phone number (OpenAlex + Wikidata + official site / Wikipedia).
  - Looks up the recommender's exact academic rank (e.g. `Assistant Professor`, `Associate Professor`) and personal faculty email.
  - Drafts a reusable, humanized recommendation letter (addressed `To Whom It May Concern,` with no destination university or programme leaked) and renders an editable Word (`.docx`) file ready for signature.
- **Humanizer + Sepia Engine**: Sentence-by-sentence `InProcessDocEditor` checks for AI-sounding patterns and flat sentence rhythm.

## Quickstart

### 1. Local Setup

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

Edit `.env` and add your keys (`OPENAI_API_KEY` or `GEMINI_API_KEY`, and `TELEGRAM_BOT_TOKEN` for the bot).

### 2. Run Tests

```bash
./scripts/run_tests.sh
```

### 3. Run Locally

```bash
# FastAPI server (http://localhost:8000)
uvicorn app.main:app --host 0.0.0.0 --port 8000

# Telegram bot (in a second terminal)
python -m app.bot.bot
```

### 4. Docker Compose

```bash
cp .env.example .env
# Fill in your API keys in .env
docker compose up --build
```

## Project Structure

```text
app/
  bot/            # Bilingual (EN/FA) aiogram v3 Telegram bot
  core/           # Settings, logging, cost tracking, bounded async queue
  db/             # SQLAlchemy async models & SQLite WAL session
  i18n/           # English & Persian UI strings
  prompts/        # CV, SOP, Recommendation, and Humanizer/Sepia prompts
  schemas/        # VerifiedFactBank & Pydantic schemas
  services/
    cv/           # Deterministic CV parser & CV enhancer
    drafting/     # InProcessDocEditor & answer validator
    evaluator/    # 100-point CV scorer & cross-document checks
    memory/       # Two-tier memory store
    recommender/  # Recommendation generator & faculty rank/email lookup
    rendering/    # ReportLab PDF & python-docx renderers
    search/       # MultiSearchRouter, programme finder, university & logo verifier
    sop/          # SOP generator
  main.py         # FastAPI entrypoint
scripts/          # Test runner & utility scripts
tests/            # Unit & E2E tests
```

## Environment Configuration

See [`.env.example`](.env.example) for all supported variables (`DATABASE_URL`, `LLM_DEFAULT_MODEL`, `LLM_FAST_MODEL`, `LLM_REASONING_MODEL`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `TELEGRAM_BOT_TOKEN`, `SEARXNG_URL`, `MAX_DAILY_USD_PER_USER`, etc.). Never commit `.env`.

## License

[MIT](LICENSE)

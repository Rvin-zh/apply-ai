# ApplyAI

PydanticAI Academic Application Assistant for **CVs**, **Statements of Purpose (SOP)**, and **Faculty Recommendation Letters**, available as a bilingual (**فارسی / English**) Telegram bot (`aiogram` v3) and a FastAPI backend.

## Features

- **Target University, Programme & Research Focus Discovery**:
  - Normalizes typos/abbreviations, discovers up to 10 relevant degree programmes (`BSc` / `MSc` / `PhD`) while preserving official track codes (e.g. `(T2A)`).
  - Prompts for an optional research/career focus to run targeted searches for courses, labs, professors (OpenAlex + web), and **CV / SOP / Admission requirements**, cached in SQLite.
- **Upload CV or Build from Scratch + 100-Point Evaluation**:
  - Deterministic PDF/DOCX CV extraction (`pymupdf` / `python-docx`) that skips generic headers (`Academic CV`, `Curriculum Vitae`) to detect the applicant's real name.
  - 4-step guided **Build CV from Scratch** flow (Identity, Education, Skills & Languages, Projects/Experience + TA/Volunteer).
  - Hybrid lexical + rubric 100-point scoring against the target programme's real requirements, guided improvement Q&A, and automatic export of both **PDF** (ligature-safe ReportLab) and **Word (`.docx`)** named `CV_<First_Last>.pdf`/`.docx`.
- **4-Step Statement of Purpose (SOP) Builder**:
  - Collects core technical question, strongest proof, university fit (showing researched courses, labs, professors, and programme SOP requirements), and post-graduation goal.
  - Explicitly preserves and cites the exact official degree & track name, outputting both **PDF** and **Word (`.docx`)** (`SOP_<First_Last>.pdf`/`.docx`).
- **Faculty Recommendation Letters (`.pdf` & `.docx`)**:
  - Fetches and verifies the home university's official seal/logo, campus address, postal code, and phone number (OpenAlex + Wikidata + official site / Wikipedia).
  - Looks up the recommender's exact academic rank and faculty email, drafts a reusable letter (`To Whom It May Concern,`), and exports both **PDF** and editable **Word (`.docx`)**.
- **Interactive Document Editing (`✏️ Edit`)**:
  - Every generated CV, SOP, and Recommendation Letter includes an inline edit button so users can describe requested changes in plain text and immediately receive updated PDF & DOCX files.
- **Humanizer + Sepia Engine**:
  - Sentence-by-sentence `InProcessDocEditor` removes AI clichés, formulaic phrasing, and flat sentence rhythm.
- **Iran Card-to-Card (Blu Bank) Payment & Wallet (`💳 کیف پول`)**:
  - Supports full package (`3,000,000` Toman) plus individual CV, SOP, Recommendation, and Edit top-up plans with unique 3-digit Toman amounts (`> base_price`).
  - **30-minute auto-pay confirmation** via `POST /api/v1/payments/sms-webhook` (compatible with Android `SmsForwarder` & Apple Shortcuts; handles Persian/Arabic numerals, dot/comma separators, and Rial/Toman units).
  - Manual receipt forwarding to `@applify_support` with inline approve/reject buttons and Admin API confirmation.

## Bot Commands

| Command | Description |
| --- | --- |
| `/start`, `/menu` | Main menu & quick-action keyboard |
| `/setup` | Set degree level, country, university, programme & research focus |
| `/new_cv` | Upload an existing CV or build one from scratch |
| `/score` | View current 100-point CV alignment score |
| `/improve` | Guided Q&A to strengthen CV & auto-send updated PDF + DOCX |
| `/new_sop` | 4-step Statement of Purpose builder (PDF + DOCX) |
| `/new_rec` | Faculty Recommendation Letter builder (PDF + DOCX) |
| `/wallet`, `/pay` | View package credits, pricing, or create a Blu Bank Card-to-Card order |
| `/status` | View profile, target university, and document status |
| `/lang` | Switch language (`فارسی` / `English`) |

## Key API Endpoints

- `GET /api/v1/health` — Service health check
- `POST /api/v1/targets/research` — Research & cache university courses, labs, professors, and requirements
- `POST /api/v1/cv/parse` — Deterministic CV upload & parsing
- `POST /api/v1/evaluate` — Alignment & cross-document consistency evaluation
- `POST /api/v1/drafts/sop` / `POST /api/v1/drafts/recommendation` — Draft SOP or Recommendation Letter
- `POST /api/v1/render/pdf` — Render ligature-safe PDF
- `POST /api/v1/payments/orders` — Create Card-to-Card order with unique Toman amount
- `POST /api/v1/payments/sms-webhook` — Auto-confirm Blu Bank deposit SMS (`X-SMS-Token` header)
- `GET /api/v1/payments/pending` — List pending orders (`X-Admin-Token` header)
- `POST /api/v1/payments/{order_id}/confirm` / `reject` — Manual admin confirmation (`X-Admin-Token` header)

## Quickstart

### 1. Local Setup

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

Edit `.env` and add your keys (`OPENAI_API_KEY` or `GEMINI_API_KEY`, `TELEGRAM_BOT_TOKEN`, and optional `PAYMENT_*` settings).

### 2. Run Tests

```bash
OTEL_SDK_DISABLED=true ./scripts/run_tests.sh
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
docker compose up --build
```

## Project Structure

```text
app/
  api/            # FastAPI routes (research, CV/SOP/rec, PDF, payments)
  bot/            # Bilingual (FA/EN) aiogram v3 Telegram bot
  core/           # Settings, logging, cost tracking, bounded async queue
  db/             # SQLAlchemy async models (UniversityKnowledge, UserMemory, PaymentOrder, BackgroundJob)
  i18n/           # Persian & English UI strings
  prompts/        # CV, SOP, Recommendation, and Humanizer/Sepia prompts
  schemas/        # VerifiedFactBank & Pydantic schemas
  services/
    cv/           # Deterministic CV parser, enhancer & interactive doc editor
    drafting/     # InProcessDocEditor & answer validator
    evaluator/    # 100-point CV scorer & cross-document checks
    memory/       # Two-tier memory store
    payments/     # Blu Bank Card-to-Card orders, SMS parser & wallet credits
    recommender/  # Recommendation generator & faculty rank/email lookup
    rendering/    # ReportLab PDF & python-docx renderers
    search/       # MultiSearchRouter, programme finder, university & logo verifier
    sop/          # SOP generator
  main.py         # FastAPI entrypoint
.github/workflows/ # CI tests & automated deployment to Oracle VM
scripts/          # Test runner & utility scripts
tests/            # Unit & E2E tests
```

## Environment Configuration

See [`.env.example`](.env.example) for all supported variables (`DATABASE_URL`, `LLM_DEFAULT_MODEL`, `LLM_FAST_MODEL`, `LLM_REASONING_MODEL`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `TELEGRAM_BOT_TOKEN`, `PAYMENT_*`, `ADMIN_TELEGRAM_*`, `SEARXNG_URL`, `MAX_DAILY_USD_PER_USER`). Never commit `.env`.

## License

[MIT](LICENSE)

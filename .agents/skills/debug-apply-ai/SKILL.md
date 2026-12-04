---
name: debug-apply-ai
description: Debug ApplyAI Telegram bot, FastAPI endpoints, SQLite state, professor lookup, and PDF/DOCX rendering.
---

# Debugging ApplyAI

## 1. Local Tests
Run the full unit + E2E test suite with OTEL disabled:
```bash
OTEL_SDK_DISABLED=true ./scripts/run_tests.sh
```

## 2. Live VM Logs & Service Health
Use `scripts/debug_vm.sh` (pass `SSH_KEY` and `VM_HOST`):
```bash
SSH_KEY=/path/to/key ./scripts/debug_vm.sh 100
```

## 3. Inspect User State in SQLite
```bash
.venv/bin/python -c "
import asyncio, json
from sqlalchemy import select
from app.db.session import async_session_factory
from app.db.models import UserMemory

async def main():
    async with async_session_factory() as db:
        m = (await db.execute(select(UserMemory).where(UserMemory.user_id == '<USER_ID>'))).scalar_one_or_none()
        print('STEP:', m.current_step, 'LANG:', m.lang, 'REC:', json.dumps((m.fact_bank or {}).get('rec_inputs'), indent=2, ensure_ascii=False))
asyncio.run(main())
"
```

## 4. Common Failure Modes
- **Stale `rec_inputs`**: Ensure `RecommendationInputs()` is reset on `/new_rec` and `flow:rec`.
- **`TelegramBadRequest: query is too old`**: Call `await callback.answer()` at the very top of every callback handler.
- **`TelegramBadRequest: can't parse entities`**: Escape dynamic/LLM/web strings with `html.escape(...)` when using `ParseMode.HTML`.
- **FastAPI `get_logger()` TypeError in CI**: Pin `fastapi==0.115.6` or set `OTEL_SDK_DISABLED=true`.

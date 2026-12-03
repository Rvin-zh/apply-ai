import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import select

from app.core.config import settings
from app.db.models import BackgroundJob
from app.db.session import async_session_factory


class LocalAsyncQueue:
    """Bounded in-process asyncio worker pool with SQLite-persisted job state."""

    def __init__(self) -> None:
        self._semaphores = {
            "research": asyncio.Semaphore(settings.max_scrape_workers),
            "sop": asyncio.Semaphore(settings.max_llm_workers),
            "recommendation": asyncio.Semaphore(settings.max_llm_workers),
            "pdf": asyncio.Semaphore(settings.max_pdf_workers),
        }
        self._tasks: set[asyncio.Task] = set()

    async def enqueue(
        self,
        user_id: str,
        job_type: str,
        coro_fn: Callable[[], Awaitable[dict[str, Any]]],
    ) -> str:
        job_id = str(uuid.uuid4())
        async with async_session_factory() as db:
            db.add(BackgroundJob(id=job_id, user_id=user_id, job_type=job_type, status="queued", progress=0))
            await db.commit()

        sem = self._semaphores.get(job_type, asyncio.Semaphore(2))

        async def _runner() -> None:
            async with sem:
                async with async_session_factory() as db:
                    job = (await db.execute(select(BackgroundJob).where(BackgroundJob.id == job_id))).scalar_one()
                    job.status = "running"
                    job.progress = 25
                    await db.commit()
                try:
                    result = await coro_fn()
                    async with async_session_factory() as db:
                        job = (await db.execute(select(BackgroundJob).where(BackgroundJob.id == job_id))).scalar_one()
                        job.status = "completed"
                        job.progress = 100
                        job.result = result
                        await db.commit()
                except Exception as exc:
                    async with async_session_factory() as db:
                        job = (await db.execute(select(BackgroundJob).where(BackgroundJob.id == job_id))).scalar_one()
                        job.status = "failed"
                        job.error = str(exc)
                        await db.commit()

        task = asyncio.create_task(_runner())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job_id


job_queue = LocalAsyncQueue()
